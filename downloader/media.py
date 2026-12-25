import logging
import re
import time
from pathlib import PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image

from nhentai import USER_AGENT, NhentaiClient, retry_delay

FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "BMP": ".bmp"}
MAX_PAGE_BYTES = 64 * 1024 * 1024
DEFAULT_SERVERS = ("https://i.nhentai.net", "https://i2.nhentai.net")
POPULAR_FEEDS = ("popular-today", "popular-week", "popular-month")


def image_url_allowed(url):
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and bool(re.fullmatch(r"[a-z0-9.-]+\.nhentai\.net", parsed.netloc))
        and bool(re.fullmatch(r"/galleries/[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", parsed.path))
    )


class ImageRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not image_url_allowed(newurl):
            raise ValueError("图片重定向到了不支持的地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DownloadClient(NhentaiClient):
    def __init__(self, api_key):
        super().__init__(api_key)
        self.intervals["gallery"] = 6.1
        self.intervals["tags"] = 5
        self.ready_at["tags"] = 0
        self.intervals["latest"] = 5
        self.ready_at["latest"] = 0
        self.servers = None
        self.opener = build_opener(ImageRedirects())
        self.wait_until = 0

    def get(self, endpoint, path, params=None, response_type=dict):
        try:
            return super().get(endpoint, path, params, response_type)
        except HTTPError as error:
            if error.code == 429:
                self.wait_until = time.time() + retry_delay(error.headers.get("Retry-After"))
            raise

    def search_previews(self, query, page, catalog=None, feed=""):
        if feed == "latest":
            result = self.get("latest", "/galleries", {"page": page})
        elif feed in POPULAR_FEEDS:
            # The dedicated popular endpoint has no pagination. Search all galleries with pages.
            result = self.get("search", "/search", {"query": "pages:>0", "sort": feed, "page": page})
        else:
            result = self.search(query, page)
        entries = result["result"]
        tag_ids = list(dict.fromkeys(
            tag_id for item in entries for tag_id in (item.get("tag_ids") or [])
        ))
        tags = catalog.lookup(tag_ids) if catalog else {}
        missing = [tag_id for tag_id in tag_ids if tag_id not in tags]
        tags_error = False
        try:
            for start in range(0, len(missing), 100):
                batch = ",".join(map(str, missing[start:start + 100]))
                fetched = self.get("tags", "/tags/ids", {"ids": batch}, response_type=list)
                if catalog:
                    catalog.remember(fetched)
                for tag in fetched:
                    tags[tag["id"]] = {"name": tag["name"], "type": tag["type"]}
        except (OSError, ValueError, KeyError, TypeError) as error:
            tags_error = True
            logging.getLogger("downloader").warning("搜索标签预览失败：%s", error)

        previews = []
        for item in entries:
            gallery_id = int(item["id"])
            path = item.get("thumbnail") or ""
            if path and "/" not in path:
                path = f"galleries/{item.get('media_id', '')}/{path}"
            thumbnail = urljoin("https://t.nhentai.net/", path)
            item_tags = item.get("tag_ids") or []
            resolved_tags = [tags[tag_id] for tag_id in item_tags if tag_id in tags]
            previews.append({
                "id": gallery_id,
                "title": item.get("english_title") or item.get("japanese_title") or f"#{gallery_id}",
                "cover": thumbnail if image_url_allowed(thumbnail) else "",
                "tags": resolved_tags[:8],
                "more_tags": resolved_tags[8:],
                "tag_count": len(item_tags),
                "pages": item.get("num_pages"),
            })
        return {"results": previews, "page": page, "pages": result["num_pages"], "tags_error": tags_error}

    def image_urls(self, path):
        if not isinstance(path, str):
            raise ValueError("图片路径格式无效")
        if path.startswith("https://"):
            candidates = [path]
        else:
            if self.servers is None:
                servers = self.get("gallery", "/cdn").get("image_servers", [])
                self.servers = tuple(
                    (server if "://" in server else "https://" + server).rstrip("/")
                    for server in servers if isinstance(server, str)
                )
            candidates = [
                server + "/" + path.lstrip("/")
                for server in dict.fromkeys((*self.servers, *DEFAULT_SERVERS))
            ]
        urls = [url for url in candidates if image_url_allowed(url)]
        if not urls:
            raise ValueError("图片地址不符合预期")
        return urls

    def save_page(self, path, staging, number):
        partial = staging / f"{number:05}.part"
        for url in self.image_urls(path):
            try:
                with self.opener.open(Request(url, headers={"User-Agent": USER_AGENT}), timeout=25) as response:
                    if response.headers.get_content_maintype() not in ("image", "application"):
                        raise ValueError("图片服务器返回了非图片内容")
                    content = response.read(MAX_PAGE_BYTES + 1)
                if len(content) > MAX_PAGE_BYTES:
                    raise ValueError("单页图片超过 64 MiB")
                partial.write_bytes(content)
                with Image.open(partial) as image:
                    suffix = FORMATS.get(image.format)
                    image.verify()
                if suffix is None:
                    raise ValueError("Viewer 不支持该图片格式")
                partial.replace(staging / f"{number:05}{suffix}")
                return
            except HTTPError as error:
                if error.code in (401, 403, 429):
                    if error.code == 429:
                        self.wait_until = time.time() + retry_delay(error.headers.get("Retry-After"))
                    raise
                last_error = error
            except (OSError, ValueError, URLError) as error:
                last_error = error
            finally:
                partial.unlink(missing_ok=True)
        raise last_error


def gallery_pages(gallery):
    pages = gallery.get("pages")
    if not isinstance(pages, list) or not pages or len(pages) != gallery.get("num_pages"):
        raise ValueError("nHentai 返回的页数与图片清单不一致")
    numbered = {}
    for page in pages:
        number, path = page["number"], page["path"]
        if type(number) is not int or not isinstance(path, str) or not PurePosixPath(path).suffix:
            raise ValueError("nHentai 返回了无效的页码或图片路径")
        numbered[number] = path
    if sorted(numbered) != list(range(1, len(pages) + 1)):
        raise ValueError("nHentai 返回的页码不连续")
    return numbered
