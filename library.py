import logging
import hashlib
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from settings import SPLIT_PREFIX, image_source

TAG_GROUPS = ("works", "actors", "tags", "authors")
BRACKETS = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
EDGE = " .-_　"
LOG = logging.getLogger(__name__)


def titles(stem):
    """Return the original title first, then any separate translated title."""
    text = unicodedata.normalize("NFKC", stem)
    blocks = list(BRACKETS.finditer(text))

    def clean(value):
        return " ".join(BRACKETS.sub(" ", value).split()).strip(EDGE)

    # A run of bracketed labels often separates a leading translation
    # from the original title. Trailing labels alone leave no suffix.
    for block in reversed(blocks):
        if not block.group().startswith("["):
            continue
        suffix = clean(text[block.end():])
        if suffix:
            prefix = clean(text[:block.start()])
            return list(dict.fromkeys(filter(None, (suffix, prefix))))
    title = clean(text)
    return [title] if title else []


def title_key(title):
    return "".join(
        char for char in unicodedata.normalize("NFKC", title).casefold()
        if not char.isspace() and not unicodedata.category(char).startswith("P")
    )


@lru_cache(maxsize=1)
def simplified_converter():
    try:
        from opencc import OpenCC
    except ImportError:
        return None
    return OpenCC("t2s.json")


@lru_cache(maxsize=4096)
def tag_search_key(value):
    normalized = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    converter = simplified_converter()
    return converter.convert(normalized) if converter else normalized


@contextmanager
def connect(database):
    conn = sqlite3.connect(database, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


IMAGE_TYPES = {
    ".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def natural_key(path):
    return [
        tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
              for part in re.split(r"([0-9]+)", name))
        for name in path.parts
    ], path.as_posix()


def image_pages(folder, split=False):
    paths = folder.iterdir() if split else folder.rglob("*")
    return sorted(
        (path for path in paths if path.suffix.lower() in IMAGE_TYPES
         and not path.is_symlink() and path.is_file()
         and path.resolve().is_relative_to(folder)),
        key=lambda path: natural_key(path.relative_to(folder)),
    )


def image_signature(folder, split=False):
    pages = image_pages(folder, split)
    if not pages:
        return None
    digest = hashlib.sha256()
    size = 0
    for page in pages:
        stat = page.stat()
        digest.update(repr((page.relative_to(folder).as_posix(), stat.st_mtime_ns, stat.st_size)).encode())
        size += stat.st_size
    return int.from_bytes(digest.digest()[:7], "big"), size


def register_image_book(database, root, folder, album_id, tags, split=False):
    signature = image_signature(root / folder, split)
    if signature is None:
        raise ValueError("下载目录没有可入库的图片")
    with connect(database) as conn:
        book = conn.execute("""
            INSERT INTO books(source, path, mtime, size, status, album, album_source)
            VALUES (?, ?, ?, ?, 'indexed', ?, 'nhentai')
            ON CONFLICT(source, path) DO UPDATE SET
                mtime=excluded.mtime, size=excluded.size, status=excluded.status,
                album=excluded.album, album_source=excluded.album_source
            RETURNING id
        """, (image_source(root, split), folder, *signature, str(album_id))).fetchone()
        conn.execute("DELETE FROM book_tags WHERE book_id = ?", (book["id"],))
        conn.executemany("INSERT OR IGNORE INTO book_tags VALUES (?, ?, ?)",
                         ((book["id"], kind, name) for kind, names in tags.items() for name in names))


def book_name(path, root):
    return Path(path).name or root.name or root.anchor


def image_folders(root, split):
    if not split:
        for folder in root.iterdir():
            if (folder.name != ".nhentai-downloads" and not folder.is_symlink()
                    and folder.is_dir() and folder.resolve().is_relative_to(root)):
                yield folder
        return

    def raise_error(error):
        raise error

    for current, directories, filenames in os.walk(root, onerror=raise_error):
        folder = Path(current)
        directories[:] = sorted(
            name for name in directories if name != ".nhentai-downloads"
            and not (folder / name).is_symlink()
            and (folder / name).resolve().is_relative_to(root)
        )
        if any(Path(name).suffix.lower() in IMAGE_TYPES for name in filenames):
            yield folder


def discover(source, root):
    if not root.is_dir():
        raise FileNotFoundError(root)
    files = {}
    if source.startswith("images:"):
        split = source.startswith(SPLIT_PREFIX)
        for folder in image_folders(root, split):
            if signature := image_signature(folder, split):
                relative = "" if folder == root else folder.relative_to(root).as_posix()
                files[relative] = signature
    else:
        extension = ".zip" if source.startswith("zips:") else ".pdf"
        for path in root.rglob("*"):
            if path.suffix.lower() != extension or path.is_symlink() or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root):
                continue
            stat = path.stat()
            files[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
    return files


def init_database(database):
    with connect(database) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                path TEXT NOT NULL,
                mtime INTEGER NOT NULL,
                size INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                album TEXT,
                UNIQUE(source, path)
            );
            CREATE TABLE IF NOT EXISTS book_tags (
                book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                PRIMARY KEY (book_id, kind, name)
            );
            CREATE INDEX IF NOT EXISTS tags_lookup ON book_tags(kind, name, book_id);
            CREATE TABLE IF NOT EXISTS tag_overrides (
                book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                present INTEGER NOT NULL,
                PRIMARY KEY (book_id, kind, name)
            );
            CREATE VIEW IF NOT EXISTS manually_classified_books AS
                SELECT b.id AS book_id
                FROM books b
                JOIN book_tags fallback ON fallback.book_id = b.id
                   AND fallback.kind = 'tags' AND fallback.name = '未分类'
                WHERE b.status != 'indexed'
                  AND EXISTS (
                      SELECT 1 FROM tag_overrides o
                      WHERE o.book_id = b.id AND o.present = 1
                        AND NOT (o.kind = 'tags' AND o.name = '未分类')
                  );
            DROP VIEW IF EXISTS effective_book_tags;
            CREATE VIEW effective_book_tags AS
                SELECT t.book_id, t.kind, t.name
                FROM book_tags t
                LEFT JOIN tag_overrides o USING (book_id, kind, name)
                WHERE o.present IS NULL
                  AND NOT (
                      t.kind = 'tags' AND t.name = '未分类'
                      AND EXISTS (SELECT 1 FROM manually_classified_books m WHERE m.book_id = t.book_id)
                  )
                UNION ALL
                SELECT book_id, kind, name FROM tag_overrides WHERE present = 1;
            CREATE TABLE IF NOT EXISTS tag_aliases (
                kind TEXT NOT NULL,
                alias TEXT NOT NULL,
                target TEXT NOT NULL,
                PRIMARY KEY (kind, alias),
                CHECK (alias != target)
            );
            CREATE VIEW IF NOT EXISTS resolved_tag_aliases AS
                WITH RECURSIVE chain(kind, alias, target) AS (
                    SELECT kind, alias, target FROM tag_aliases
                    UNION
                    SELECT c.kind, c.alias, a.target
                    FROM chain c JOIN tag_aliases a ON a.kind = c.kind AND a.alias = c.target
                )
                SELECT c.kind, c.alias, c.target FROM chain c
                WHERE NOT EXISTS (
                    SELECT 1 FROM tag_aliases a WHERE a.kind = c.kind AND a.alias = c.target
                );
            CREATE VIEW IF NOT EXISTS visible_book_tags AS
                WITH normalized AS (
                    SELECT t.book_id, t.kind, COALESCE(a.target, t.name) AS name
                    FROM effective_book_tags t
                    LEFT JOIN resolved_tag_aliases a ON a.kind = t.kind AND a.alias = t.name
                )
                SELECT DISTINCT n.book_id, n.kind, n.name
                FROM normalized n
                WHERE NOT EXISTS (
                    SELECT 1 FROM tag_overrides o
                    WHERE o.book_id = n.book_id AND o.kind = n.kind AND o.name = n.name
                      AND o.present = 0
                );
            COMMIT;
        """)
        conn.execute("BEGIN IMMEDIATE")
        columns = {column["name"] for column in conn.execute("PRAGMA table_info(books)")}
        if "favorite" not in columns:
            conn.execute("ALTER TABLE books ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")
        if "album_source" not in columns:
            conn.execute("ALTER TABLE books ADD COLUMN album_source TEXT")
            conn.execute("UPDATE books SET album_source = 'jm' WHERE album IS NOT NULL")


def scan(sources, database, report=None):
    with connect(database) as conn:
        for position, (source, root) in enumerate(sources.items()):
            if report:
                report("discover", position, len(sources))
            # Take the snapshot before discovery. A concurrent download may add
            # a book while we walk the tree, and must not be pruned by this scan.
            existing = conn.execute(
                "SELECT id, path, mtime, size FROM books WHERE source = ?", (source,)
            ).fetchall()
            files = discover(source, root)
            total = len(existing) + len(files)
            if report:
                report("scan", 0, total)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                for done, row in enumerate(existing, 1):
                    if report and done % 100 == 0:
                        report("scan", done, total)
                    signature = files.get(row["path"])
                    if signature == (row["mtime"], row["size"]):
                        continue
                    if signature is None:
                        conn.execute("DELETE FROM books WHERE id = ? AND mtime = ? AND size = ?",
                                     (row["id"], row["mtime"], row["size"]))
                        continue
                    # Preserve favorites and manual overrides when the content changes.
                    updated = conn.execute("""
                        UPDATE books SET mtime=?, size=?, status='pending', album=NULL, album_source=NULL
                        WHERE id=? AND mtime=? AND size=?
                    """, (*signature, row["id"], row["mtime"], row["size"]))
                    if updated.rowcount:
                        conn.execute("DELETE FROM book_tags WHERE book_id = ?", (row["id"],))
                items = list(files.items())
                for start in range(0, len(items), 200):
                    batch = items[start:start + 200]
                    conn.executemany("""
                        INSERT INTO books(source, path, mtime, size) VALUES (?, ?, ?, ?)
                        ON CONFLICT(source, path) DO NOTHING
                    """, ((source, path, *signature) for path, signature in batch))
                    if report:
                        report("scan", len(existing) + start + len(batch), total)
                conn.execute("""
                    INSERT OR IGNORE INTO book_tags(book_id, kind, name)
                    SELECT id, 'tags', '未分类' FROM books WHERE source = ? AND status = 'unmatched'
                """, (source,))


def make_client(credentials):
    import jmcomic

    jmcomic.JmModuleConfig.disable_jm_log()
    username, password = credentials
    option = jmcomic.JmOption.default()
    option.client.postman.src_dict["meta_data"].setdefault("timeout", 20)
    client = option.build_jm_client()
    if username:
        client.login(username, password)
    return client


TRAILING_NUMBER = re.compile(r"(\d+(?:\.\d+)?)$")
TRAILING_CJK = re.compile(r"([一二三四五六七八九十壹贰貳参參肆伍陆陸柒捌玖拾])$")
CJK_NUMBERS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    "十": 10, "壹": 1, "贰": 2, "貳": 2, "参": 3, "參": 3, "肆": 4, "伍": 5, "陆": 6,
    "陸": 6, "柒": 7, "捌": 8, "玖": 9, "拾": 10,
}


def trailing_volume(key):
    found = TRAILING_NUMBER.search(key)
    if found:
        return found.group(1).lstrip("0") or "0"
    found = TRAILING_CJK.search(key)
    if found:
        return str(CJK_NUMBERS[found.group(1)])
    return None


ROMAN_VOLUME = re.compile(r"(?<![a-z])(viii|vii|iii|ix|iv|vi|ii|v|i|x)$", re.I)


def volume_compatible(query, candidate):
    query, candidate = (unicodedata.normalize("NFKC", name).casefold() for name in (query, candidate))
    left, right = trailing_volume(query), trailing_volume(candidate)
    if left is not None and right is not None and left != right:
        return False
    roman = [ROMAN_VOLUME.search(text) for text in (query, candidate)]
    return not all(roman) or roman[0].group() == roman[1].group()


def title_score(query, candidate):
    """Rank near matches after exact title checks."""
    shorter, longer = sorted((query, candidate), key=len)
    if len(shorter) < 5:
        return 0.0
    if shorter in longer:
        return 0.6 + 0.4 * len(shorter) / len(longer)
    matcher = SequenceMatcher(None, query, candidate, autojunk=False)
    return matcher.ratio()


def find_album(client, candidates, fuzzy=False):
    best_score, best_id = 0, None
    for title in candidates:
        key = title_key(title)
        if not key:
            continue
        hits = 0
        score, match = 0, None
        for number in range(1, 4):
            page = client.search_site(search_query=title, page=number)
            single = page.single_album if page.is_single_album else None
            results = [(single.album_id, single.name)] if single else page
            for album_id, result_title in results:
                hits += 1
                for part in titles(result_title):
                    other = title_key(part)
                    if key == other:
                        return single or client.get_album_detail(str(album_id)), "indexed"
                    if fuzzy and volume_compatible(title, part):
                        similarity = title_score(key, other)
                        if similarity > score:
                            score, match = similarity, album_id
            if single or number >= page.page_count:
                break
        if score > best_score and score >= (0.5 if hits <= 6 else 0.55):
            best_score, best_id = score, match
    if best_id is not None:
        return client.get_album_detail(str(best_id)), "indexed"
    return None, "unmatched"


def index_pending(sources, database, client_factory, refresh=False, retry_failed=False,
                  nhentai_lookup=None, report=None, should_stop=None, fuzzy_jm=False):
    if not sources:
        return

    placeholders = ",".join("?" for _ in sources)
    with connect(database) as conn:
        pending = conn.execute(f"""
            SELECT id, source, path, status FROM books
            WHERE source IN ({placeholders})
              AND (status = 'pending' OR ? OR (? AND status != 'indexed'))
            ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'indexed' THEN 2 ELSE 1 END,
                     path, source
        """, (*sources, refresh, retry_failed)).fetchall()
    if not pending:
        return

    jm_client = None
    jm_init_error = None

    def lookup_jm(candidates, _title):
        nonlocal jm_client, jm_init_error
        if jm_init_error is not None:
            raise jm_init_error
        if jm_client is None:
            try:
                jm_client = client_factory()
            except Exception as error:
                jm_init_error = error
                raise
        return find_album(jm_client, candidates, fuzzy_jm)[0]

    providers = [("jm", lookup_jm)]
    if nhentai_lookup is not None:
        providers.insert(0, ("nhentai", nhentai_lookup))

    for position, book in enumerate(pending):
        if should_stop and should_stop():
            return
        if report:
            report("index", position, len(pending))
        path = Path(book["path"])
        title = (book_name(path, sources[book["source"]])
                 if book["source"].startswith("images:") else path.stem)
        candidates = titles(title)
        failed = False
        for album_source, lookup in providers if candidates else ():
            try:
                album = lookup(candidates, title)
                if album is None:
                    continue
                tags = [
                    (book["id"], kind, name.strip())
                    for kind in TAG_GROUPS
                    for name in getattr(album, kind)
                    if name.strip()
                ]
            except Exception as error:
                LOG.warning("索引失败 [%s] %s (%s)", album_source, book["path"], type(error).__name__)
                failed = True
                continue
            status = "indexed"
            break
        else:
            album, album_source, tags = None, None, []
            status = "error" if failed else "unmatched"

        if album is None and book["status"] == "indexed":
            LOG.warning("刷新未获得新标签，保留已有标签 %s", book["path"])
            continue

        if status == "unmatched":
            tags.append((book["id"], "tags", "未分类"))

        with connect(database) as conn:
            updated = conn.execute(
                "UPDATE books SET status = ?, album = ?, album_source = ? WHERE id = ? AND status = ?",
                (status, album.album_id if album else None, album_source if album else None,
                 book["id"], book["status"]),
            )
            if not updated.rowcount:
                continue
            if status != "error":
                conn.execute("DELETE FROM book_tags WHERE book_id = ?", (book["id"],))
            conn.executemany("INSERT OR IGNORE INTO book_tags VALUES (?, ?, ?)", tags)
        LOG.info("%s %s", status, book["path"])
    if report:
        report("index", len(pending), len(pending))
