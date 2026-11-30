"""ArchVault CLI & desktop entry point."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser
from typing import Any, Callable

from werkzeug.serving import make_server

from .db import Database
from .scale import detect_system_scale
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
    scale_info_holder: dict[str, Callable[[], dict[str, Any]] | None] = {"fn": None}
    apply_scale_holder: dict[str, Callable[[dict[str, Any]], None] | None] = {"fn": None}

    def pick_proxy(mode: str) -> str:
        fn = pick_cb_holder.get("fn")
        return fn(mode) if fn else ""

    def scale_info_proxy() -> dict[str, Any]:
        fn = scale_info_holder.get("fn")
        if fn is not None:
            return fn()
        info = detect_system_scale(probe_gsettings=True)
        info["desktop_runtime"] = False
        return info

    def apply_scale_proxy(settings: dict[str, Any]) -> None:
        fn = apply_scale_holder.get("fn")
        if fn is not None:
            fn(settings)

    desktop_mode = not (args.browser or args.headless)
    flask_app = create_app(
        db=db,
        pick_path_callback=pick_proxy if desktop_mode else None,
        scale_info_callback=scale_info_proxy if desktop_mode else None,
        apply_scale_callback=apply_scale_proxy if desktop_mode else None,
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

        def _register_scale(
            info_fn: Callable[[], dict[str, Any]],
            apply_fn: Callable[[dict[str, Any]], None],
        ) -> None:
            scale_info_holder["fn"] = info_fn
            apply_scale_holder["fn"] = apply_fn

        rc = run_desktop_window(
            url,
            port_ready_cb=_register_picker,
            scale_ready_cb=_register_scale,
            get_settings_cb=db.get_settings,
        )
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
