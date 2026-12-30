import argparse
import io
import logging
import lzma
import os
import re
import shutil
import stat
import subprocess
import zlib
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Event, Lock, Thread
from zipfile import BadZipFile, ZipFile
from urllib.parse import unquote

from PIL import Image, ImageOps

from flask import Flask, abort, jsonify, request, send_file
from werkzeug.security import check_password_hash, generate_password_hash

from instance import AlreadyRunning, existing_url, local_url, serve, viewer_server
from library import (IMAGE_TYPES, TAG_GROUPS, book_name, connect, discover, image_pages,
                     index_pending, init_database, make_client, natural_key, scan, tag_search_key)
from nhentai import NhentaiClient
from settings import (DIR_FIELDS, OPTIONS, SPLIT_PREFIX, default_paths, load_config, roots,
                      save_config, user_changes, validate)

BASE = Path(__file__).resolve().parent
PAGE_SIZE = re.compile(r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)", re.M)
PREVIEW_LIMIT = 500
MAX_ZIP_PAGE_BYTES = 64 * 1024 * 1024
ZIP_ERRORS = (BadZipFile, RuntimeError, EOFError, lzma.LZMAError, zlib.error)
PAGE_ROT = re.compile(r"^Page\s+(\d+) rot:\s+(\d+)", re.M)


def poppler(*command):
    return subprocess.run(command, check=True, capture_output=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          env={**os.environ, "LC_ALL": "C"}).stdout


@lru_cache(maxsize=128)
def page_sizes(path, mtime, size):
    info = poppler("pdfinfo", "-f", "1", "-l", "2147483647", str(path)).decode(errors="replace")
    rotations = dict(PAGE_ROT.findall(info))
    sizes = []
    for page, width, height in PAGE_SIZE.findall(info):
        dimensions = [float(width), float(height)]
        if int(rotations.get(page, 0)) % 180:
            dimensions.reverse()
        sizes.append(dimensions)
    return sizes


@lru_cache(maxsize=128)
def cached_image_pages(folder, signature, split):
    return image_pages(folder, split)


def dimensions_of(source):
    with Image.open(source) as image:
        width, height = image.size
        if image.getexif().get(274) in (5, 6, 7, 8):
            return [height, width]
        return [width, height]


@lru_cache(maxsize=1024)
def image_dimensions(path, mtime, size):
    return dimensions_of(path)


@lru_cache(maxsize=128)
def zip_entries(path, mtime, size):
    with ZipFile(path) as archive:
        pages = []
        for entry in archive.infolist():
            name = PurePosixPath(entry.filename.replace('\\', "/"))
            if (entry.is_dir() or name.suffix.lower() not in IMAGE_TYPES
                    or any(part.startswith(".") or part == "__MACOSX" for part in name.parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                continue
            if entry.file_size > MAX_ZIP_PAGE_BYTES or entry.flag_bits & 1:
                continue
            pages.append((entry, name))
        return sorted(pages, key=lambda page: natural_key(page[1]))


@lru_cache(maxsize=128)
def zip_page_sizes(path, mtime, size):
    dimensions = []
    with ZipFile(path) as archive:
        for entry, _ in zip_entries(path, mtime, size):
            try:
                with archive.open(entry) as source:
                    dimensions.append(dimensions_of(source))
            except (OSError, Image.DecompressionBombError) + ZIP_ERRORS:
                dimensions.append([1, 1])
    return dimensions


def thumbnail_response(source):
    with Image.open(source) as original:
        thumbnail = ImageOps.exif_transpose(original).convert("RGB")
        thumbnail.thumbnail((420, 420))
        output = io.BytesIO()
        thumbnail.save(output, "JPEG", quality=85)
        output.seek(0)
    return send_file(output, mimetype="image/jpeg", max_age=86400)


def create_app(config_path, database, no_jm=False, base=BASE):
    app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="/assets")
    app.config["MAX_CONTENT_LENGTH"] = 32_768
    lock = Lock()
    config = load_config(config_path, base)
    setup_required = not config["admin_password_hash"]
    restart_required = False
    sources = {} if setup_required else roots(config, base)
    worker = None
    queued = None
    stop_index = Event()
    progress = {}
    job_error = ""
    nhentai = NhentaiClient(config["nhentai_api_key"])

    def local_setup():
        return request.remote_addr in ("127.0.0.1", "::1")

    def report(phase, done, total):
        nonlocal progress
        # Publish only counters. Paths and credentials require administrator access.
        progress = {"phase": phase, "done": done, "total": total}

    def start_job(targets, refresh=False, retry_failed=False):
        """Called under lock. Coalesce overlapping requests into one follow-up job."""
        nonlocal worker, queued, job_error, nhentai
        if worker is not None:
            if queued:
                previous, full_refresh, retry = queued
                targets = {**previous, **targets}
                refresh |= full_refresh
                retry_failed |= retry
            queued = (targets, refresh, retry_failed)
            return True

        current = sources
        targets = {key: current[key] for key in targets if key in current}
        if not targets and (no_jm or not current):
            return False
        credentials = (config["jm_username"], config["jm_password"])
        fuzzy_jm = config["fuzzy_jm"]
        if nhentai.api_key != config["nhentai_api_key"]:
            nhentai = NhentaiClient(config["nhentai_api_key"])
        stop_index.clear()
        job_error = ""
        report("discover" if targets else "index", 0, 0)

        def run():
            nonlocal worker, queued, job_error, progress
            try:
                if targets:
                    scan(targets, database, report)
                if not no_jm and not stop_index.is_set():
                    report("index", 0, 0)
                    index_pending(current, database, lambda: make_client(credentials),
                                  refresh=refresh, retry_failed=retry_failed,
                                  nhentai_lookup=nhentai.find_album, fuzzy_jm=fuzzy_jm,
                                  report=report, should_stop=stop_index.is_set)
            except Exception:
                logging.exception("扫描或标签更新失败")
                job_error = "扫描或标签更新失败，请检查书库目录和日志后重试。"
            finally:
                with lock:
                    worker = None
                    progress = {}
                    if queued:
                        follow_up, queued = queued, None
                        start_job(*follow_up)

        worker = Thread(target=run, daemon=True)
        worker.start()
        return False

    if not setup_required:
        database.parent.mkdir(parents=True, exist_ok=True)
        init_database(database)
        with lock:
            start_job(sources)

    @app.get("/api/status")
    def status():
        with lock:
            response = jsonify(running=worker is not None, queued=queued is not None,
                               error=job_error, **progress)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/api/setup", methods=["GET", "POST"])
    def setup():
        nonlocal config, setup_required, restart_required
        with lock:
            if request.method == "POST":
                if not setup_required:
                    return jsonify(error="首次配置已关闭"), 409
                values = request.get_json(silent=True)
                if not isinstance(values, dict):
                    return jsonify(error="配置格式无效"), 400
                password = values.get("admin_password")
                if not isinstance(password, str) or not password.strip():
                    return jsonify(error="请输入管理员密码"), 400
                try:
                    updated = validate({
                        **config,
                        **user_changes(values),
                        "admin_password_hash": generate_password_hash(password),
                    }, base)
                    save_config(config_path, updated)
                except (ValueError, OSError) as error:
                    return jsonify(error=str(error)), 400
                config = updated
                setup_required = False
                restart_required = True
            response = jsonify(
                setup_required=setup_required,
                restart_required=restart_required,
                default_paths=default_paths(base) if setup_required else {},
                can_preview=local_setup(),
            )
            response.headers["Cache-Control"] = "no-store"
            return response

    def check_admin():
        password = unquote(request.headers.get("X-Admin-Password", ""))
        if not password or not check_password_hash(config["admin_password_hash"], password):
            abort(403)

    @app.route("/api/settings", methods=["GET", "POST"])
    def settings():
        nonlocal config, sources
        with lock:
            if setup_required or restart_required:
                return jsonify(error="请完成首次配置并重启 Viewer"), 409
            check_admin()
            if request.method == "POST":
                if not request.is_json:
                    return jsonify(error="请提交 JSON 配置"), 400
                values = request.get_json()
                if not isinstance(values, dict):
                    return jsonify(error="配置格式无效"), 400
                updated = {**config, **user_changes(values)}
                if values.get("clear_password") is True:
                    updated["jm_password"] = ""
                elif values.get("jm_username") == "" and not values.get("jm_password"):
                    updated["jm_password"] = ""
                elif not values.get("jm_password"):
                    updated["jm_password"] = config["jm_password"]
                if values.get("clear_nhentai_api_key") is True:
                    updated["nhentai_api_key"] = ""
                elif "nhentai_api_key" not in values or (
                    isinstance(values["nhentai_api_key"], str) and not values["nhentai_api_key"].strip()
                ):
                    updated["nhentai_api_key"] = config["nhentai_api_key"]
                try:
                    updated = validate(updated, base)
                    updated_sources = roots(updated, base)
                    save_config(config_path, updated)
                except (ValueError, OSError) as error:
                    return jsonify(error=str(error)), 400
                added = {key: root for key, root in updated_sources.items() if key not in sources}
                config, sources = updated, updated_sources
                if worker is not None:
                    stop_index.set()
                start_job(sources if values.get("rescan") is True else added,
                          refresh=values.get("refresh") is True, retry_failed=True)

            response = jsonify(
                **{key: config[key] for key in (*DIR_FIELDS, *OPTIONS)},
                scan_started=worker is not None, queued=queued is not None,
                jm_username=config["jm_username"], has_password=bool(config["jm_password"]),
                has_nhentai_api_key=bool(config["nhentai_api_key"]),
            )
            response.headers["Cache-Control"] = "no-store"
            return response

    @app.post("/api/preview")
    def preview():
        with lock:
            if setup_required:
                if not local_setup():
                    return jsonify(error="首次配置时请在主机上预览书库"), 403
            else:
                check_admin()
            values = request.get_json(silent=True)
            if not isinstance(values, dict):
                return jsonify(error="配置格式无效"), 400
            try:
                changes = user_changes(values)
                paths = {key: changes[key] for key in (*DIR_FIELDS, "split_images") if key in changes}
                preview_sources = roots(validate({**config, **paths}, base), base)
            except (ValueError, OSError) as error:
                return jsonify(error=str(error)), 400

        found = []
        total = 0
        try:
            for source, root in preview_sources.items():
                kind = ("images" if source.startswith("images:")
                        else "zips" if source.startswith("zips:") else "pdf")
                files = discover(source, root)
                names = sorted(book_name(path, root) for path in files)
                total += len(names)
                found.append({
                    "kind": kind, "root": str(root), "count": len(names),
                    "names": names[:PREVIEW_LIMIT], "truncated": len(names) > PREVIEW_LIMIT,
                })
        except OSError as error:
            logging.warning("扫描预览失败：%s", error)
            return jsonify(error="无法读取文件夹：" + str(error)), 400
        response = jsonify(total=total, sources=found)
        response.headers["Cache-Control"] = "no-store"
        return response

    def book_path(book_id):
        with lock:
            current = sources
        if not current:
            abort(404)
        with connect(database) as conn:
            book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if book is None or book["source"] not in current:
            abort(404)
        root = current[book["source"]]
        candidate = root / book["path"]
        path = candidate.resolve()
        kind = book["source"].split(":", 1)[0] if book["source"].startswith(("images:", "zips:")) else "pdf"
        if candidate.is_symlink() or not path.is_relative_to(root):
            abort(404)
        if not (path.is_dir() if kind == "images" else path.is_file()):
            abort(404)
        return path, kind, book["mtime"], book["source"].startswith(SPLIT_PREFIX)

    @app.get("/")
    def home():
        return app.send_static_file("index.html")

    @app.post("/api/library/refresh")
    def refresh_library():
        if not request.is_json:
            return jsonify(error="请提交 JSON 请求"), 400
        with lock:
            if setup_required or restart_required:
                return jsonify(error="请完成首次配置并重启 Viewer"), 409
            waiting = start_job(sources, retry_failed=True)
            return jsonify(queued=waiting, indexing=worker is not None)

    @app.get("/api/library")
    def library():
        with lock:
            current = sources
            indexing = worker is not None
        books = {}
        if current:
            placeholders = ",".join("?" for _ in current)
            with connect(database) as conn:
                rows = conn.execute(f"""
                    SELECT b.id, b.source, b.path, b.favorite,
                        CASE WHEN m.book_id IS NULL THEN b.status ELSE 'manual' END AS status,
                        b.album_source, t.kind, t.name
                    FROM books b
                    LEFT JOIN manually_classified_books m ON b.id = m.book_id
                    LEFT JOIN visible_book_tags t ON b.id = t.book_id
                    WHERE b.source IN ({placeholders})
                    ORDER BY b.path, t.kind, t.name
                """, tuple(current)).fetchall()
            for row in rows:
                book = books.setdefault(row["id"], {
                    "id": row["id"], "name": book_name(row["path"], current[row["source"]]),
                    "favorite": bool(row["favorite"]), "status": row["status"], "tag_source": row["album_source"], "tags": [],
                })
                if row["kind"]:
                    book["tags"].append({"kind": row["kind"], "name": row["name"]})
        response = jsonify(list(books.values()))
        response.headers["X-Indexing"] = "1" if indexing else "0"
        return response

    @app.get("/api/tags/suggestions")
    def tag_suggestions():
        kind = request.args.get("kind")
        if kind not in TAG_GROUPS:
            return jsonify(error="无法识别标签类别"), 400
        query = tag_search_key(request.args.get("q", ""))
        merge = request.args.get("scope") == "merge"
        with lock:
            if setup_required or restart_required:
                return jsonify([])
            current = tuple(sources)
        if not merge and (not query or not current):
            return jsonify([])

        counts = {}
        with connect(database) as conn:
            if current:
                placeholders = ",".join("?" for _ in current)
                counts = dict(conn.execute(f"""
                    SELECT t.name, COUNT(*)
                    FROM visible_book_tags t JOIN books b ON b.id = t.book_id
                    WHERE t.kind = ? AND b.source IN ({placeholders})
                    GROUP BY t.name
                """, (kind, *current)))
            if merge:
                aliases = conn.execute(
                    "SELECT alias, target FROM tag_aliases WHERE kind = ?", (kind,)
                ).fetchall()
                for alias in aliases:
                    counts.setdefault(alias["target"], 0)
                for alias in aliases:
                    counts.pop(alias["alias"], None)

        matches = []
        for name, uses in counts.items():
            key = tag_search_key(name)
            position = key.find(query)
            if position >= 0:
                matches.append((key != query, position, -uses, name))
        return jsonify([name for _, _, _, name in sorted(matches)[:12]])

    @app.route("/api/tag-aliases", methods=["GET", "POST", "DELETE"])
    def tag_aliases():
        method = request.method
        if method != "GET":
            values = request.get_json(silent=True)
            if not isinstance(values, dict):
                return jsonify(error="标签数据无效"), 400
            kind, alias = values.get("kind"), values.get("alias")
            if kind not in TAG_GROUPS or not isinstance(alias, str) or not alias.strip():
                return jsonify(error="请选择标签类别并填写原标签"), 400
            alias = alias.strip()
            if method == "POST":
                target = values.get("target")
                if not isinstance(target, str) or not target.strip():
                    return jsonify(error="请填写要合并到的标签"), 400
                target = target.strip()

        with lock:
            if setup_required or restart_required:
                return jsonify(error="请完成首次配置并重启 Viewer"), 409
            with connect(database) as conn:
                if method == "POST":
                    conn.execute("BEGIN IMMEDIATE")
                    circular = conn.execute("""
                        WITH RECURSIVE chain(name) AS (
                            SELECT ?
                            UNION
                            SELECT a.target FROM tag_aliases a JOIN chain c ON a.alias = c.name
                            WHERE a.kind = ?
                        )
                        SELECT 1 FROM chain WHERE name = ?
                    """, (target, kind, alias)).fetchone()
                    if circular:
                        return jsonify(error="不能合并到自身，也不能创建循环合并"), 400
                    conn.execute("""
                        INSERT INTO tag_aliases(kind, alias, target) VALUES (?, ?, ?)
                        ON CONFLICT(kind, alias) DO UPDATE SET target = excluded.target
                    """, (kind, alias, target))
                elif method == "DELETE":
                    conn.execute("DELETE FROM tag_aliases WHERE kind = ? AND alias = ?", (kind, alias))
                rows = conn.execute("SELECT kind, alias, target FROM tag_aliases ORDER BY kind, alias").fetchall()
        return jsonify([dict(row) for row in rows])

    @app.put("/api/books/<int:book_id>/favorite")
    def set_favorite(book_id):
        values = request.get_json(silent=True)
        if not isinstance(values, dict) or type(values.get("favorite")) is not bool:
            return jsonify(error="收藏状态无效"), 400
        with lock:
            if not sources:
                abort(404)
            placeholders = ",".join("?" for _ in sources)
            with connect(database) as conn:
                updated = conn.execute(
                    f"UPDATE books SET favorite = ? WHERE id = ? AND source IN ({placeholders})",
                    (values["favorite"], book_id, *sources),
                )
                if not updated.rowcount:
                    abort(404)
        return jsonify(favorite=values["favorite"])

    @app.post("/api/books/<int:book_id>/tags")
    def edit_tag(book_id):
        values = request.get_json(silent=True)
        if not isinstance(values, dict):
            return jsonify(error="标签数据无效"), 400
        kind, name, present = values.get("kind"), values.get("name"), values.get("present")
        if kind not in TAG_GROUPS or not isinstance(name, str) or not name.strip() or type(present) is not bool:
            return jsonify(error="请填写标签类别和名称"), 400

        with lock:
            if not sources:
                abort(404)
            with connect(database) as conn:
                book = conn.execute("SELECT source FROM books WHERE id = ?", (book_id,)).fetchone()
                if book is None or book["source"] not in sources:
                    abort(404)
                name = name.strip()
                resolved = conn.execute("""
                    SELECT target FROM resolved_tag_aliases WHERE kind = ? AND alias = ?
                """, (kind, name)).fetchone()
                if resolved:
                    name = resolved["target"]
                conn.execute("""
                    INSERT INTO tag_overrides(book_id, kind, name, present) VALUES (?, ?, ?, ?)
                    ON CONFLICT(book_id, kind, name) DO UPDATE SET present = excluded.present
                """, (book_id, kind, name, present))
                tags = conn.execute("""
                    SELECT kind, name FROM visible_book_tags WHERE book_id = ? ORDER BY kind, name
                """, (book_id,)).fetchall()
        return jsonify([dict(tag) for tag in tags])

    @app.get("/api/books/<int:book_id>/pages")
    def pages(book_id):
        path, kind, signature, split = book_path(book_id)
        try:
            if kind == "images":
                dimensions = []
                for image in cached_image_pages(path, signature, split):
                    if image.is_symlink() or not image.resolve().is_relative_to(path):
                        dimensions.append([1, 1])
                        continue
                    try:
                        stat = image.stat()
                        dimensions.append(image_dimensions(image, stat.st_mtime_ns, stat.st_size))
                    except (OSError, Image.DecompressionBombError):
                        dimensions.append([1, 1])
            else:
                stat = path.stat()
                get_sizes = zip_page_sizes if kind == "zips" else page_sizes
                dimensions = get_sizes(path, stat.st_mtime_ns, stat.st_size)
        except (OSError, subprocess.SubprocessError) + ZIP_ERRORS:
            abort(422)
        if not dimensions:
            abort(422)
        return jsonify(dimensions)

    @app.get("/api/books/<int:book_id>/cover")
    def cover_image(book_id):
        return page_image(book_id, 1, cover=True)

    @app.get("/api/books/<int:book_id>/pages/<int:page>")
    def page_image(book_id, page, cover=False):
        path, kind, signature, split = book_path(book_id)
        try:
            if kind == "images":
                entries = cached_image_pages(path, signature, split)
                if not 1 <= page <= len(entries):
                    abort(404)
                entry = entries[page - 1]
                image = entry.resolve()
                if entry.is_symlink() or not image.is_relative_to(path) or not image.is_file():
                    abort(404)
                if not cover:
                    return send_file(image, mimetype=IMAGE_TYPES[entry.suffix.lower()])
                return thumbnail_response(image)

            stat = path.stat()
            if kind == "zips":
                entries = zip_entries(path, stat.st_mtime_ns, stat.st_size)
                if not 1 <= page <= len(entries):
                    abort(404)
                entry, name = entries[page - 1]
                with ZipFile(path) as archive, archive.open(entry) as source:
                    if cover:
                        return thumbnail_response(source)
                    data = source.read(MAX_ZIP_PAGE_BYTES + 1)
                    if len(data) > MAX_ZIP_PAGE_BYTES:
                        abort(422)
                return send_file(io.BytesIO(data), mimetype=IMAGE_TYPES[name.suffix.lower()], max_age=86400)

            if not 1 <= page <= len(page_sizes(path, stat.st_mtime_ns, stat.st_size)):
                abort(404)
            image = poppler("pdftoppm", "-f", str(page), "-l", str(page), "-scale-to",
                            "420" if cover else "1800", "-singlefile", "-jpeg", str(path))
        except (OSError, subprocess.SubprocessError, Image.DecompressionBombError) + ZIP_ERRORS:
            abort(422)
        return send_file(io.BytesIO(image), mimetype="image/jpeg", max_age=86400)

    return app


def main():
    parser = argparse.ArgumentParser(description="内网同人志阅读器")
    parser.add_argument("--config", type=Path, default=BASE / "data" / "config.json")
    parser.add_argument("--db", type=Path, default=BASE / "data" / "library.sqlite3")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-jm", action="store_true", help="跳过 JM 和 nHentai 标签查询")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if any(not shutil.which(command) for command in ("pdfinfo", "pdftoppm")):
        logging.warning("缺少 Poppler，PDF 暂无法阅读；图片阅读仍可用")
    database = args.db.resolve()

    def create():
        return create_app(args.config.resolve(), database, args.no_jm)

    try:
        with viewer_server(database, args.host, args.port, create) as (server, stop):
            logging.info("Viewer 已启动 %s", local_url(args.host, server.server_port))
            serve(server, stop)
    except AlreadyRunning:
        logging.warning("已有 Viewer 在运行 %s", existing_url(database, args.host) or "")
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
