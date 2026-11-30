"""Native PyQt6 + QWebEngineView desktop window for ArchVault."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from PyQt6.QtCore import QObject, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QIcon, QKeySequence, QShortcut
from PyQt6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QFileDialog, QMainWindow

ICON_PATH = Path(__file__).parent / "assets" / "archvault.svg"


class _DialogBridge(QObject):
    """Marshals native QFileDialog calls from Flask worker threads onto the Qt main thread."""

    request_dialog = pyqtSignal(str, object)

    def __init__(self, parent_widget: QMainWindow) -> None:
        super().__init__(parent_widget)
        self._parent = parent_widget
        self.request_dialog.connect(self._open_on_main_thread)

    def pick_path(self, mode: str) -> str:
        result_q: queue.Queue[str] = queue.Queue(maxsize=1)
        self.request_dialog.emit(mode, result_q)
        return result_q.get()

    def _open_on_main_thread(self, mode: str, result_q: queue.Queue[str]) -> None:
        start_dir = str(Path.home() / "Downloads")
        if not Path(start_dir).is_dir():
            start_dir = str(Path.home())
        if mode == "dir":
            chosen = QFileDialog.getExistingDirectory(self._parent, "Select Folder", str(Path.home()))
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self._parent,
                "Select App, Binary, AppImage, Script, or Archive",
                start_dir,
                "All Files (*);;AppImages (*.AppImage);;Archives (*.tar.gz *.tgz *.tar.xz *.tar.zst *.zip *.7z);;Scripts (*.sh *.py *.js)",
            )
        result_q.put(chosen or "")


class _ExternalSafePage(QWebEnginePage):
    """Opens external http/https links in the user's system browser instead of navigating away."""

    def __init__(self, profile: QWebEngineProfile, base_origin: str, parent: QObject | None = None) -> None:
        super().__init__(profile, parent)
        self._base_origin = base_origin

    def acceptNavigationRequest(self, url: QUrl, nav_type: QWebEnginePage.NavigationType, is_main_frame: bool) -> bool:
        if is_main_frame:
            url_str = url.toString()
            if not url_str.startswith(self._base_origin):
                subprocess.Popen(["xdg-open", url_str], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return False
        return super().acceptNavigationRequest(url, nav_type, is_main_frame)


class _DropWebView(QWebEngineView):
    """Forwards Dolphin/OS file drop paths directly into the web app's drop handler."""

    def dragEnterEvent(self, event) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # type: ignore[override]
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # type: ignore[override]
        mime = event.mimeData()
        if mime.hasUrls():
            local_paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]
            if local_paths:
                js_payload = json.dumps(local_paths)
                self.page().runJavaScript(f"window.archvaultOnNativeDrop && window.archvaultOnNativeDrop({js_payload});")
                event.acceptProposedAction()
                return
        super().dropEvent(event)


def run_desktop_window(url: str, port_ready_cb: Callable[[Callable[[str], str]], None] | None = None) -> int:
    """Launch the PyQt6 QWebEngineView window pointing at the local ArchVault server."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("ArchVault")
    app.setDesktopFileName("archvault")
    if ICON_PATH.is_file():
        app.setWindowIcon(QIcon(str(ICON_PATH)))

    window = QMainWindow()
    window.setWindowTitle("ArchVault — Arch Linux Package, Curl & Bin Manager")
    window.resize(1380, 880)
    window.setMinimumSize(960, 640)
    if ICON_PATH.is_file():
        window.setWindowIcon(QIcon(str(ICON_PATH)))

    bridge = _DialogBridge(window)
    if port_ready_cb is not None:
        port_ready_cb(bridge.pick_path)

    view = _DropWebView(window)
    profile = QWebEngineProfile.defaultProfile()
    profile.downloadRequested.connect(lambda dl: dl.accept())
    page = _ExternalSafePage(profile, url.rstrip("/"), view)
    page.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
    view.setPage(page)
    view.setUrl(QUrl(url))
    window.setCentralWidget(view)

    QShortcut(QKeySequence("F5"), window, activated=view.reload)
    QShortcut(QKeySequence("Ctrl+R"), window, activated=view.reload)

    window.show()
    return app.exec()
