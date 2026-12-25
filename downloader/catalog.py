import gzip
import json
import logging
import sqlite3
import time
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError, URLError

from nhentai import retry_delay

from .media import DownloadClient

TAG_TYPES = ("tag", "artist", "group", "parody", "character", "language", "category")
LOG = logging.getLogger("downloader")


class Catalog:
    def __init__(self, open_db, get_key):
        self.open = open_db
        self.get_key = get_key
        self.lock = Lock()
        self.worker = None
        with self.open() as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS nhentai_tags (
                    id INTEGER PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL,
                    normalized TEXT NOT NULL, slug TEXT NOT NULL, count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nhentai_tag_sync (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    status TEXT NOT NULL DEFAULT 'idle',
                    category INTEGER NOT NULL DEFAULT 0,
                    page INTEGER NOT NULL DEFAULT 1,
                    pages INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO nhentai_tag_sync (id) VALUES (1);
            """)
            if db.execute("SELECT status FROM nhentai_tag_sync").fetchone()["status"] == "idle":
                with gzip.open(Path(__file__).with_name("tags.json.gz"), "rt", encoding="utf-8") as seed:
                    rows = json.load(seed)
                db.executemany("""
                    INSERT OR IGNORE INTO nhentai_tags (id, type, name, normalized, slug, count)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, ((tag_id, kind, name, name.casefold(), slug, count)
                      for tag_id, kind, name, slug, count in rows))
                db.execute("""
                    UPDATE nhentai_tag_sync SET status='done', category=? WHERE status='idle'
                """, (len(TAG_TYPES),))
        if self.status()["status"] == "running":
            self.start()

    def status(self):
        with self.open() as db:
            state = dict(db.execute("SELECT * FROM nhentai_tag_sync").fetchone())
            state["count"] = db.execute("SELECT COUNT(*) FROM nhentai_tags").fetchone()[0]
        state["type"] = TAG_TYPES[state["category"]] if state["category"] < len(TAG_TYPES) else ""
        state["types"] = list(TAG_TYPES)
        return state

    def start(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return
            with self.open() as db, db:
                db.execute("""
                    UPDATE nhentai_tag_sync SET
                        category=CASE WHEN status='done' THEN 0 ELSE category END,
                        page=CASE WHEN status='done' THEN 1 ELSE page END,
                        pages=CASE WHEN status='done' THEN 0 ELSE pages END,
                        error=CASE WHEN status='running' THEN error ELSE '' END,
                        status='running', updated_at=?
                    WHERE id=1
                """, (time.time(),))
            self.worker = Thread(target=self.run, name="nhentai-tag-sync", daemon=True)
            self.worker.start()

    def save(self, db, tags):
        rows = [(tag["id"], tag["type"], tag["name"], tag["name"].casefold(),
                 tag.get("slug") or "", tag.get("count") or 0) for tag in tags]
        db.executemany("""
            INSERT INTO nhentai_tags VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET type=excluded.type, name=excluded.name,
                normalized=excluded.normalized, slug=excluded.slug, count=excluded.count
        """, rows)

    def remember(self, tags):
        with self.open() as db, db:
            self.save(db, tags)

    def lookup(self, ids):
        ids = list(set(ids))
        if not ids:
            return {}
        with self.open() as db:
            return {row["id"]: {"name": row["name"], "type": row["type"]}
                    for row in db.execute(
                        "SELECT id, name, type FROM nhentai_tags WHERE id IN (" +
                        ",".join("?" for _ in ids) + ")", ids)}

    def suggest(self, query, kind):
        query = query.casefold()
        with self.open() as db:
            return [dict(row) for row in db.execute("""
                SELECT id, type, name, slug, count FROM nhentai_tags
                WHERE (?='' OR type=?) AND instr(normalized, ?)>0
                ORDER BY (instr(normalized, ?)=1) DESC, count DESC, normalized, id
                LIMIT 30
            """, (kind, kind, query, query))]

    def failure(self, message, retry_at=0):
        with self.open() as db, db:
            db.execute("UPDATE nhentai_tag_sync SET status=?, error=?, retry_at=?, updated_at=?",
                       ("running" if retry_at else "failed", message, retry_at, time.time()))
        LOG.warning("标签同步：%s", message)

    def run(self):
        client = None
        while True:
            state = self.status()
            remaining = state["retry_at"] - time.time()
            if remaining > 0:
                time.sleep(min(remaining, 30))
                continue
            category, page, kind = state["category"], state["page"], state["type"]
            try:
                key = self.get_key()
                if client is None or client.api_key != key:
                    client = DownloadClient(key)
                payload = client.get("tags", f"/tags/{kind}", {"page": page, "sort": "name", "per_page": 50})
                tags, pages = payload["result"], payload["num_pages"]
                if not isinstance(tags, list) or type(pages) is not int or pages < 0:
                    raise ValueError("标签分页响应格式无效")
                finished = page >= pages
                next_category = category + int(finished)
                done = next_category == len(TAG_TYPES)
                with self.open() as db, db:
                    self.save(db, tags)
                    db.execute("""
                        UPDATE nhentai_tag_sync SET status=?, category=?, page=?, pages=?,
                            retry_at=0, error='', updated_at=?
                    """, ("done" if done else "running", next_category, 1 if finished else page + 1,
                          0 if finished else pages, time.time()))
                LOG.info("标签同步 %s %s/%s：获得 %s 条", kind, page, pages, len(tags))
                if done:
                    return
            except HTTPError as error:
                delay = retry_delay(error.headers.get("Retry-After")) if error.code == 429 else 60
                self.failure(f"{kind} 第 {page} 页：HTTP {error.code}",
                             time.time() + max(5, delay) if error.code == 429 or error.code >= 500 else 0)
                if error.code != 429 and error.code < 500:
                    return
            except (URLError, TimeoutError) as error:
                self.failure(f"{kind} 第 {page} 页：{error}", time.time() + 60)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
                self.failure(f"{kind} 第 {page} 页：{error}")
                return
