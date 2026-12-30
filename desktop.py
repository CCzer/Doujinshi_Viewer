"""桌面版外壳：后台线程跑 Flask，外面套一个 pywebview 原生窗口。

双击 exe 即可使用，不需要浏览器、不需要记 IP。窗口里就是网页版那套界面。
"""

import argparse
import ctypes
import logging
import os
import sys
import threading
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryFile

from instance import AlreadyRunning, existing_url, local_url, serve, viewer_server
from viewer import create_app

TITLE = "同人志书库"
LOG = logging.getLogger("desktop")


def app_dir():
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


def resource_dir():
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def writable(path):
    try:
        path.mkdir(parents=True, exist_ok=True)
        with TemporaryFile(dir=path):
            pass
        return True
    except OSError:
        return False


def resolve_data_dir(explicit):
    """配置和数据库放哪：优先命令行，其次 exe 同级 data，最后 %LOCALAPPDATA%."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    from_env = os.environ.get("DOUJINSHI_VIEWER_DATA")
    if from_env:
        return Path(from_env).expanduser().resolve()
    local = app_dir() / "data"
    if writable(local):
        return local
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DoujinshiViewer" / "data"


def screen_size():
    try:
        user32 = ctypes.windll.user32
        width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        if width > 200 and height > 200:
            return width, height
    except Exception:
        pass
    return 1600, 900


def window_geometry():
    screen_width, screen_height = screen_size()
    width = min(1360, int(screen_width * 0.92))
    height = min(920, int(screen_height * 0.88))
    x = max(0, (screen_width - width) // 2)
    y = max(0, (screen_height - height) // 2)
    return width, height, x, y


def message_box(text, title=TITLE):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x00000010 | 0x00000000)
    except Exception:
        print(text, file=sys.stderr)


def run_window(server, stop, url, browser):
    if not browser:
        closed = threading.Event()
        thread = None
        try:
            import webview
            width, height, x, y = window_geometry()
            window = webview.create_window(TITLE, url, width=width, height=height, x=x, y=y,
                                           min_size=(900, 620))

            def run():
                serve(server, stop, closed)
                if not closed.is_set():
                    window.destroy()

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            webview.start()
            return
        except Exception:
            LOG.exception("内置窗口启动失败，改用默认浏览器")
        finally:
            closed.set()
            if thread is not None:
                thread.join()
    webbrowser.open(url)
    serve(server, stop)


def main():
    parser = argparse.ArgumentParser(description="同人志书库 桌面版")
    parser.add_argument("--data", type=Path, help="配置和数据库所在目录")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址，内网访问用")
    parser.add_argument("--port", type=int, default=0, help="监听端口，默认自动选择")
    parser.add_argument("--no-jm", action="store_true", help="跳过联网打标签")
    parser.add_argument("--browser", action="store_true", help="用默认浏览器打开而不是内置窗口")
    args = parser.parse_args()

    data_dir = resolve_data_dir(args.data)
    data_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        data_dir / "desktop.log", maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(handlers=[handler], level=logging.INFO)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    LOG.info("启动，数据目录 %s", data_dir)

    for candidate in (resource_dir() / "poppler", app_dir() / "poppler"):
        if candidate.is_dir():
            os.environ["PATH"] = str(candidate) + os.pathsep + os.environ.get("PATH", "")
            LOG.info("使用内置 Poppler：%s", candidate)
            break

    database = data_dir / "library.sqlite3"

    def create():
        return create_app(data_dir / "config.json", database, no_jm=args.no_jm, base=app_dir())

    try:
        with viewer_server(database, args.host, args.port or None, create) as (server, stop):
            url = local_url(args.host, server.server_port)
            LOG.info("服务就绪 %s", url)
            run_window(server, stop, url, args.browser)
    except AlreadyRunning:
        url = existing_url(database, args.host)
        if url:
            webbrowser.open(url)
        else:
            message_box("已有 Viewer 在启动中，请稍后重试。")
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, SystemExit) as error:
        LOG.exception("服务启动失败")
        message_box(f"服务启动失败，请检查端口和 desktop.log。{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
