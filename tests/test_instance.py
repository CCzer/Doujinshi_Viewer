import tempfile
import unittest
from pathlib import Path
from threading import Event, Thread
from urllib.request import urlopen

from flask import Flask

from instance import AlreadyRunning, existing_url, reserve, serve, viewer_server


class InstanceTest(unittest.TestCase):
    def test_database_lock_is_released_and_scoped(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "library.sqlite3"
            with reserve(database), reserve(database.with_name("other.sqlite3")):
                with self.assertRaises(AlreadyRunning), reserve(database):
                    self.fail("Second launcher acquired the database")
            with reserve(database):
                pass

    def test_local_stop_and_port_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "library.sqlite3"
            app = Flask(__name__)
            app.add_url_rule("/", "index", lambda: "ok")
            with viewer_server(database, "127.0.0.1", 0, lambda: app) as (server, stop):
                closed = Event()
                thread = Thread(target=serve, args=(server, stop, closed), daemon=True)
                thread.start()
                try:
                    with urlopen(existing_url(database, "0.0.0.0"), timeout=3) as response:
                        self.assertEqual(response.read(), b"ok")
                    stop.touch()
                    thread.join(3)
                    self.assertFalse(thread.is_alive())
                finally:
                    closed.set()
                    thread.join(3)
            self.assertFalse(stop.exists())
            self.assertFalse(database.with_name(database.name + ".port").exists())
