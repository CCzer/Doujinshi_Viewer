import json
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from werkzeug.security import generate_password_hash

import library
import settings
from downloader.__main__ import read_config
from viewer import create_app


class LibraryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.config = self.base / "config.json"
        self.database = self.base / "library.sqlite3"
        self.auth = {"X-Admin-Password": "test"}
        self.a, self.b = self.base / "a", self.base / "b"
        self.a.mkdir()
        self.b.mkdir()

    def start(self, **values):
        settings.save_config(self.config, {
            "admin_password_hash": generate_password_hash("test", method="pbkdf2:sha256:1000"),
            **values,
        })
        self.client = create_app(self.config, self.database, True, self.base).test_client()
        self.wait()

    def wait(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.client.get("/api/status").get_json()
            if not status["running"]:
                self.assertFalse(status["error"])
                return
            time.sleep(0.01)
        self.fail("Background scan did not finish")

    def save(self, **values):
        response = self.client.post("/api/settings", headers=self.auth, json=values)
        self.assertEqual(response.status_code, 200, response.data)
        self.wait()
        return response.get_json()

    def books(self):
        return {book["name"]: book for book in self.client.get("/api/library").get_json()}

    def image(self, path, width=5):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (width, 4)).save(path)

    def test_legacy_paths_and_credentials(self):
        self.start(images_dir="a", pdf_dir="b", jm_username="test", jm_password="hidden",
                   nhentai_api_key="secret")
        self.assertEqual(read_config(self.config, self.base), (self.a, "secret", False))
        result = self.save(images_dirs=[" a ", "", str(self.a), "b"], nhentai_api_key="")
        self.assertEqual(result["images_dirs"], ["a", "b"])
        self.assertEqual(result["pdf_dirs"], ["b"])
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("hidden", json.dumps(result))
        self.assertTrue(result["has_password"])
        self.assertEqual(read_config(self.config, self.base), (self.a, "secret", False))
        self.assertEqual(self.save(images_dir="b")["images_dirs"], ["b"])
        for invalid in (["a", 3], ["missing"], {"path": "a"}):
            with self.assertRaises(ValueError):
                settings.validate({"pdf_dirs": invalid}, self.base)

    def test_setup_preview_is_local_and_read_only(self):
        (self.b / "sample.pdf").touch()
        client = create_app(self.config, self.database, True, self.base).test_client()
        data = {"pdf_dirs": ["a", "b"]}
        response = client.post("/api/preview", json=data, environ_overrides={"REMOTE_ADDR": "192.0.2.1"})
        self.assertEqual(response.status_code, 403)
        result = client.post("/api/preview", json=data).get_json()
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["sources"][1]["names"], ["sample.pdf"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.database.exists())
        data.update(admin_password="test", split_images=True, fuzzy_jm=True)
        self.assertTrue(client.post("/api/setup", json=data).get_json()["restart_required"])
        self.assertEqual(client.post("/api/preview", json=data).status_code, 403)
        self.assertTrue(settings.load_config(self.config, self.base)["fuzzy_jm"])

    def test_incremental_scan_and_refresh(self):
        (self.a / "old.pdf").touch()
        self.start(pdf_dir="a")
        (self.a / "later.pdf").touch()
        (self.b / "new.pdf").touch()
        (self.b / "new.ZIP").touch()
        self.save(pdf_dirs=["a", "b"], zip_dirs=["b"])
        self.assertEqual(set(self.books()), {"old.pdf", "new.pdf", "new.ZIP"})
        self.save(refresh=True)
        self.assertNotIn("later.pdf", self.books())
        self.client.post("/api/library/refresh", json={})
        self.wait()
        self.assertIn("later.pdf", self.books())
        self.save(pdf_dirs=[])
        self.assertEqual(set(self.books()), {"new.ZIP"})

    def test_chapters_and_per_folder_pages(self):
        self.image(self.a / "cover.png")
        self.image(self.a / "book/10.png", 10)
        self.image(self.a / "book/2.png", 2)
        self.image(self.a / "book/sub/chapter/1.png")
        self.image(self.a / ".nhentai-downloads/123/1.png")
        self.start(images_dir="a")
        self.assertEqual(set(self.books()), {"book"})
        book = self.books()["book"]["id"]
        self.client.put(f"/api/books/{book}/favorite", json={"favorite": True})
        self.assertEqual(len(self.client.get(f"/api/books/{book}/pages").get_json()), 3)
        self.save(split_images=True)
        self.assertEqual(set(self.books()), {"a", "book", "chapter"})
        split = self.books()["book"]["id"]
        self.assertEqual(self.client.get(f"/api/books/{split}/pages").get_json(), [[2, 4], [10, 4]])
        self.assertEqual(self.client.get(f"/api/books/{book}/pages").status_code, 404)
        self.save(split_images=False)
        self.assertTrue(self.books()["book"]["favorite"])

    def test_download_registers_in_first_root_and_survives_rescan(self):
        self.start(images_dirs=["a", "b"], split_images=True)
        root, _, split = read_config(self.config, self.base)
        self.image(root / "sample/1.png")
        library.register_image_book(self.database, root, "sample", 123, {"tags": ["sample"]}, split)
        self.save(rescan=True)
        self.assertEqual(self.books()["sample"]["tag_source"], "nhentai")
        self.assertEqual(self.books()["sample"]["tags"][0]["name"], "sample")

    def test_rescan_keeps_favorites_and_manual_tags_on_changed_books(self):
        self.image(self.a / "title/1.png")
        self.start(images_dir="a")
        book_id = self.books()["title"]["id"]
        self.client.put(f"/api/books/{book_id}/favorite", json={"favorite": True})
        self.client.post(f"/api/books/{book_id}/tags",
                         json={"kind": "tags", "name": "manual", "present": True})
        self.image(self.a / "title/2.png")
        self.save(rescan=True)
        book = self.books()["title"]
        self.assertTrue(book["favorite"])
        self.assertEqual(book["tags"], [{"kind": "tags", "name": "manual"}])

    def test_index_prefers_nhentai_and_keeps_metadata_on_failed_refresh(self):
        (self.a / "Example.pdf").touch()
        self.start(pdf_dir="a")
        sources = settings.roots(settings.load_config(self.config, self.base), self.base)
        album = SimpleNamespace(album_id=7, tags=["example"], authors=[], actors=[], works=[])
        client = Mock()
        lookup = Mock(return_value=album)
        library.index_pending(sources, self.database, client, nhentai_lookup=lookup)
        client.assert_not_called()
        self.assertEqual(self.books()["Example.pdf"]["tag_source"], "nhentai")
        lookup.return_value = None
        client.return_value.search_site.return_value = Results()
        with self.assertLogs("library", level="WARNING"):
            library.index_pending(sources, self.database, client, refresh=True, nhentai_lookup=lookup)
        self.assertEqual(self.books()["Example.pdf"]["tags"][0]["name"], "example")

    def test_refresh_during_scan_queues_and_hides_paths(self):
        self.start(pdf_dir="a")
        entered, resume = Event(), Event()
        original = library.discover

        def slow_scan(source, root):
            entered.set()
            resume.wait(3)
            return original(source, root)

        with patch("library.discover", side_effect=slow_scan) as discover:
            self.client.post("/api/library/refresh", json={})
            try:
                self.assertTrue(entered.wait(2))
                status = self.client.get("/api/status").get_json()
                self.assertEqual(status["phase"], "discover")
                self.assertNotIn(self.base.name, json.dumps(status))
                self.assertEqual(self.client.get("/api/library").status_code, 200)
                for _ in range(2):
                    self.assertTrue(self.client.post("/api/library/refresh", json={}).get_json()["queued"])
            finally:
                resume.set()
            self.wait()
            self.assertEqual(discover.call_count, 2)


class Results(list):
    is_single_album = False
    page_count = 1


class MatchingTest(unittest.TestCase):
    def test_similar_titles_are_optional_and_exact_wins(self):
        client = Mock()
        client.search_site.return_value = Results([(1, "Sample Title Extra")])
        self.assertEqual(library.find_album(client, ["Sample Title"])[1], "unmatched")
        self.assertEqual(library.find_album(client, ["Sample Title"], True)[1], "indexed")
        client.search_site.return_value.append((2, "Sample Title"))
        library.find_album(client, ["Sample Title"], True)
        client.get_album_detail.assert_called_with("2")

    def test_different_volumes_are_not_matches(self):
        for left, right in (("2", "3"), ("二", "三"), ("II", "III")):
            client = Mock()
            client.search_site.return_value = Results([(1, "A Long Title " + right)])
            self.assertIsNone(library.find_album(client, ["A Long Title " + left], True)[0])

    def test_exact_short_single_result(self):
        album = SimpleNamespace(name="短篇", album_id=5)
        client = Mock()
        client.search_site.return_value = SimpleNamespace(is_single_album=True, single_album=album)
        self.assertIs(library.find_album(client, ["短篇"], True)[0], album)
        client.get_album_detail.assert_not_called()
