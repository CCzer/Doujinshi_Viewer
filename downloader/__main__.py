import argparse
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError, URLError

from flask import Flask, jsonify, render_template, request, send_from_directory

from library import init_database, register_image_book
from nhentai import viewer_tags
from settings import folder_list

from .catalog import Catalog, TAG_TYPES
from .media import FORMATS, POPULAR_FEEDS, DownloadClient, gallery_pages

BASE = Path(__file__).resolve().parents[1]
STAGING = ".nhentai-downloads"
LOG = logging.getLogger("downloader")
GALLERY = re.compile(r"(?:https://nhentai\.net/g/)?([1-9][0-9]{0,11})/?")


def read_config(path, base):
    config = json.loads(path.read_text(encoding="utf-8"))
    paths = folder_list(config, "images_dirs")
    if not paths:
        raise ValueError("请在 Viewer 中配置图片书库目录")
    root = (base / Path(paths[0]).expanduser()).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Viewer 图片书库路径不是目录")
    return root, config.get("nhentai_api_key", "").strip(), config.get("split_images", False)


def folder_name(title, gallery_id):
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title).strip(" .")
    clean = clean.encode("utf-8")[:190].decode("utf-8", "ignore").rstrip(" .")
    return f"{clean or 'nHentai'} [NH {gallery_id}]"


class Queue:
    def __init__(self, database, config, base, viewer_database=None):
        self.database, self.config, self.base = database, config, base
        self.viewer_database = viewer_database or base / "data/library.sqlite3"
        if database.resolve() == self.viewer_database.resolve():
            raise ValueError("下载任务和 Viewer 书库须使用各自的数据库文件")
        database.parent.mkdir(parents=True, exist_ok=True)
        with self.open() as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'queued',
                stage TEXT NOT NULL DEFAULT '等待下载', title TEXT NOT NULL DEFAULT '',
                done INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '', folder TEXT NOT NULL DEFAULT '',
                retry_at REAL NOT NULL DEFAULT 0, added_at REAL NOT NULL
            )""")
            db.execute("UPDATE jobs SET status='queued', stage='等待恢复' WHERE status='running'")

    def open(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        return closing(db)

    def update(self, gallery_id, **fields):
        assignments = ", ".join(f"{key}=?" for key in fields)
        with self.open() as db, db:
            db.execute(f"UPDATE jobs SET {assignments} WHERE id=?", (*fields.values(), gallery_id))

    def index_download(self, gallery_id, root, folder, tags, split):
        self.update(gallery_id, stage="写入 Viewer 书库")
        register_image_book(self.viewer_database, root, folder, gallery_id, tags, split)
        self.update(gallery_id, status="done", stage="已入库")
        LOG.info("任务 %s：已入库 %s", gallery_id, folder)

    def download(self, job, client, root, split=False):
        gallery_id = job["id"]
        marker = root / job["folder"] / ".nhentai-complete"
        if job["folder"] and marker.is_file():
            saved = marker.read_text(encoding="utf-8")
            tags = json.loads(saved) if saved else viewer_tags(client.gallery(gallery_id))
            self.index_download(gallery_id, root, job["folder"], tags, split)
            return

        gallery = client.gallery(gallery_id)
        pages = gallery_pages(gallery)
        tags = viewer_tags(gallery)
        names = gallery.get("title") or {}
        title = names.get("english") or names.get("japanese") or names.get("pretty") or str(gallery_id)
        folder = folder_name(title, gallery_id)
        target = root / folder
        staging = root / STAGING / str(gallery_id)
        staging.mkdir(parents=True, exist_ok=True)

        self.update(gallery_id, title=title, total=len(pages), done=0, stage="下载图片", folder=folder)
        LOG.info("任务 %s：开始处理 %s 页", gallery_id, len(pages))
        for number, path in sorted(pages.items()):
            self.update(gallery_id, stage=f"下载第 {number} 页")
            if not any((staging / f"{number:05}{suffix}").is_file() for suffix in FORMATS.values()):
                client.save_page(path, staging, number)
                time.sleep(0.5)
            self.update(gallery_id, done=number)

        self.update(gallery_id, stage="发布到 Viewer 书库")
        if target.exists():
            raise FileExistsError(f"目标目录已存在：{folder}")
        (staging / ".nhentai-complete").write_text(json.dumps(tags, ensure_ascii=False), encoding="utf-8")
        staging.rename(target)
        self.index_download(gallery_id, root, folder, tags, split)

    def run(self):
        client = None
        while True:
            remaining = client.wait_until - time.time() if client else 0
            if remaining > 0:
                time.sleep(min(1, remaining))
                continue
            with self.open() as db, db:
                job = db.execute("""UPDATE jobs SET status='running', stage='读取画廊', error='', retry_at=0
                    WHERE id=(SELECT id FROM jobs WHERE status='queued'
                              ORDER BY added_at, id LIMIT 1)
                    AND NOT EXISTS (SELECT 1 FROM jobs WHERE status='queued' AND retry_at>?)
                    RETURNING *""", (time.time(),)).fetchone()
            if job is None:
                time.sleep(1)
                continue
            gallery_id = job["id"]
            try:
                root, key, split = read_config(self.config, self.base)
                if client is None or client.api_key != key:
                    client = DownloadClient(key)
                self.download(job, client, root, split)
            except HTTPError as error:
                message = f"nHentai 返回 HTTP {error.code}"
                if error.code == 429:
                    self.update(gallery_id, status="queued", stage="上游限流，等待重试",
                                error=message, retry_at=client.wait_until)
                else:
                    self.update(gallery_id, status="failed", error=message)
                LOG.warning("任务 %s：%s", gallery_id, message)
            except (OSError, URLError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
                message = f"{type(error).__name__}: {error}"
                self.update(gallery_id, status="failed", error=message)
                LOG.exception("任务 %s 失败", gallery_id)


def create_app(queue):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 32_768
    search_lock = Lock()
    search_client = None
    feed_cache = {}
    catalog = Catalog(queue.open, lambda: json.loads(
        queue.config.read_text(encoding="utf-8")).get("nhentai_api_key", "").strip())

    @app.get("/")
    @app.get("/pages/<int(min=1,max=999999):page>")
    def home(page=1):
        return render_template("index.html", view="download", tag_types=TAG_TYPES, page=page)

    @app.get("/styles/viewer.css")
    def viewer_styles():
        return send_from_directory(BASE / "static", "style.css")

    @app.get("/discover")
    @app.get("/discover/pages/<int(min=1,max=999999):page>")
    def discover(page=1):
        return render_template("index.html", view="discover", tag_types=TAG_TYPES, page=page)

    @app.get("/api/tags")
    def local_tags():
        query = request.args.get("q", "").strip()
        kind = request.args.get("type", "")
        if len(query) > 200 or (kind and kind not in TAG_TYPES):
            return jsonify(error="标签查询参数无效"), 400
        return jsonify(results=catalog.suggest(query, kind))

    @app.get("/api/tags/sync")
    def tag_sync_status():
        return jsonify(catalog.status())

    @app.post("/api/tags/sync")
    def sync_tags():
        if request.get_json(silent=True) != {}:
            return jsonify(error="请提交 JSON 请求"), 400
        catalog.start()
        return jsonify(catalog.status()), 202

    @app.get("/api/search")
    @app.get("/api/discover")
    def search():
        nonlocal search_client
        feed = request.args.get("feed", "latest") if request.path == "/api/discover" else ""
        if feed == "popular":
            feed = "popular-today"
        query = request.args.get("q", "").strip()
        page = request.args.get("page", "1")
        if not re.fullmatch(r"[1-9][0-9]{0,5}", page):
            return jsonify(error="页码无效"), 400
        if request.path == "/api/discover" and feed not in ("latest", *POPULAR_FEEDS):
            return jsonify(error="发现列表或页码无效"), 400
        if not feed and not 1 <= len(query) <= 200:
            return jsonify(error="请输入 1–200 个字符的关键词和有效的页码"), 400
        if not search_lock.acquire(blocking=False):
            return jsonify(error="已有搜索请求正在处理，请稍后再试"), 429
        try:
            _, key, _ = read_config(queue.config, queue.base)
            if search_client is None or search_client.api_key != key:
                search_client = DownloadClient(key)
                feed_cache.clear()
            cache_key = (feed, page)
            if feed and (cached := feed_cache.get(cache_key)) and time.monotonic() < cached[0]:
                return jsonify(cached[1])
            remaining = search_client.wait_until - time.time()
            if remaining > 0:
                return jsonify(error=f"nHentai 暂时限流，请约 {int(remaining) + 1} 秒后再试"), 429
            result = search_client.search_previews(query, int(page), catalog, feed)
            if feed and not result["tags_error"]:
                if len(feed_cache) >= 32:
                    feed_cache.pop(next(iter(feed_cache)))
                feed_cache[cache_key] = (time.monotonic() + 120, result)
            return jsonify(result)
        except HTTPError as error:
            LOG.warning("在线搜索失败：上游 HTTP %s", error.code)
            return jsonify(error=f"nHentai 搜索返回 HTTP {error.code}"), 429 if error.code == 429 else 502
        except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
            LOG.exception("在线搜索失败")
            return jsonify(error=f"在线搜索失败：{type(error).__name__}: {error}"), 502
        finally:
            search_lock.release()

    @app.get("/api/jobs")
    def jobs():
        try:
            root, key, _ = read_config(queue.config, queue.base)
            settings = {"images_dir": str(root), "has_api_key": bool(key)}
        except (OSError, ValueError) as error:
            settings = {"error": str(error)}
        with queue.open() as db:
            jobs = db.execute("SELECT * FROM jobs ORDER BY added_at DESC, id DESC LIMIT 10").fetchall()
        return jsonify(settings=settings, jobs=[dict(job) for job in jobs])

    @app.post("/api/jobs")
    def submit():
        values = request.get_json(silent=True)
        if not isinstance(values, dict) or not isinstance(values.get("links"), str):
            return jsonify(error="请提交画廊链接或编号"), 400
        lines = values["links"].split()
        matches = [GALLERY.fullmatch(line) for line in lines]
        if not matches or len(matches) > 100 or not all(matches):
            return jsonify(error="每批请输入 1–100 个 nHentai 画廊链接或数字编号"), 400
        ids = dict.fromkeys(int(match[1]) for match in matches)
        with queue.open() as db, db:
            result = db.executemany(
                "INSERT OR IGNORE INTO jobs (id, added_at) VALUES (?, ?)",
                ((gallery_id, time.time()) for gallery_id in ids),
            )
            added = result.rowcount
        return jsonify(added=added, existing=len(ids) - added), 202

    @app.post("/api/jobs/<int:gallery_id>/retry")
    def retry(gallery_id):
        if request.get_json(silent=True) != {} or not 0 < gallery_id < 10**12:
            return jsonify(error="重试请求无效"), 400
        with queue.open() as db, db:
            result = db.execute("""UPDATE jobs SET status='queued', stage='等待重试',
                error='', retry_at=0 WHERE id=? AND status='failed'""", (gallery_id,))
        if not result.rowcount:
            return jsonify(error="任务不存在或当前无法重试"), 409
        return jsonify(queued=True), 202

    return app


def main():
    import fcntl

    parser = argparse.ArgumentParser(description="nHentai 网页下载器")
    parser.add_argument("--config", type=Path, default=BASE / "data/config.json")
    parser.add_argument("--viewer-base", type=Path, default=BASE)
    parser.add_argument("--db", type=Path, default=BASE / "data/nhentai-downloads.sqlite3")
    parser.add_argument("--viewer-db", type=Path, default=BASE / "data/library.sqlite3")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.db = args.db.resolve()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with args.db.with_suffix(args.db.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("该任务数据库已有下载器进程在使用")
        queue = Queue(args.db, args.config.resolve(), args.viewer_base.resolve(), args.viewer_db.resolve())
        queue.viewer_database.parent.mkdir(parents=True, exist_ok=True)
        init_database(queue.viewer_database)
        Thread(target=queue.run, daemon=True, name="nhentai-queue").start()
        create_app(queue).run(host=args.host, port=args.port, threaded=True)


if __name__ == "__main__":
    main()
