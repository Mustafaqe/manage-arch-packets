"""ArchVault CLI & desktop entry point."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser
from typing import Callable

from werkzeug.serving import make_server

from .db import Database
from .server import create_app


def _find_free_port(preferred: int = 47891) -> int:
    for candidate in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", candidate))
                return int(s.getsockname()[1])
            except OSError:
                continue
    raise RuntimeError("Could not bind a localhost port for ArchVault.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="archvault",
        description="ArchVault — Track, visualize, install from curl, and manage Arch packages & bin apps",
    )
    parser.add_argument("--browser", action="store_true", help="Open UI in your web browser instead of Qt desktop window")
    parser.add_argument("--headless", action="store_true", help="Run the local HTTP server without opening a window")
    parser.add_argument("--port", type=int, default=47891, help="Preferred localhost port (default: 47891)")
    args = parser.parse_args(argv)

    port = _find_free_port(args.port)
    url = f"http://127.0.0.1:{port}"
    db = Database()

    pick_cb_holder: dict[str, Callable[[str], str] | None] = {"fn": None}

    def pick_proxy(mode: str) -> str:
        fn = pick_cb_holder.get("fn")
        return fn(mode) if fn else ""

    flask_app = create_app(
        db=db,
        pick_path_callback=None if (args.browser or args.headless) else pick_proxy,
    )
    httpd = make_server("127.0.0.1", port, flask_app, threaded=True)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    if args.headless:
        print(f"ArchVault server running at {url}", flush=True)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            httpd.shutdown()
            return 0

    if args.browser:
        print(f"Opening ArchVault in browser: {url}", flush=True)
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            httpd.shutdown()
            return 0

    try:
        from .desktop_window import run_desktop_window

        def _register_picker(fn: Callable[[str], str]) -> None:
            pick_cb_holder["fn"] = fn

        rc = run_desktop_window(url, port_ready_cb=_register_picker)
        httpd.shutdown()
        return rc
    except Exception as exc:
        print(f"Desktop window unavailable ({exc}); opening in browser at {url}", file=sys.stderr)
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            httpd.shutdown()
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
