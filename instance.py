"""Reserve one Viewer per database and publish its local URL to other launchers."""

import os
import time
from contextlib import contextmanager
from threading import Event

from werkzeug.serving import make_server


class AlreadyRunning(Exception):
    pass


@contextmanager
def reserve(database):
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_name(database.name + ".lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise AlreadyRunning from error
        yield


def local_url(host, port):
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    if host == "::":
        host = "::1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/"


def existing_url(database, host):
    for _ in range(20):
        try:
            port = int(database.with_name(database.name + ".port").read_text(encoding="ascii"))
            if 0 < port < 65536:
                return local_url(host, port)
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    return None


@contextmanager
def viewer_server(database, host, port, create):
    with reserve(database):
        port_file = database.with_name(database.name + ".port")
        stop_file = database.with_name(database.name + ".stop")
        port_file.unlink(missing_ok=True)
        stop_file.unlink(missing_ok=True)
        app = create()
        try:
            server = make_server(host, 8000 if port is None else port, app, threaded=True)
        except SystemExit:
            if port is not None:
                raise
            server = make_server(host, 0, app, threaded=True)
        with server:
            port_file.write_text(str(server.server_port), encoding="ascii")
            try:
                yield server, stop_file
            finally:
                port_file.unlink(missing_ok=True)
                stop_file.unlink(missing_ok=True)


def serve(server, stop_file, closed=None):
    """Also accept a local stop request from stop.bat on Windows."""
    if closed is None and os.name != "nt":
        return server.serve_forever()
    closed = closed or Event()
    server.timeout = 0.5
    while not closed.is_set() and not stop_file.exists():
        server.handle_request()
