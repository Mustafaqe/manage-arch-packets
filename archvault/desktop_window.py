"""Native PyQt6 + QWebEngineView desktop window for ArchVault."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from PyQt6.QtCore import QEvent, QObject, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QIcon, QKeyEvent, QKeySequence, QScreen, QShortcut
from PyQt6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineSettings,
)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import QApplication, QFileDialog, QMainWindow

from .scale import detect_system_scale, resolve_scale_state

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
        elif mode == "icon":
            icon_start = str(Path.home() / "Pictures")
            if not Path(icon_start).is_dir():
                icon_start = start_dir
            chosen, _ = QFileDialog.getOpenFileName(
                self._parent,
                "Select App Icon Image",
                icon_start,
                "Image & Icon Files (*.svg *.svgz *.png *.jpg *.jpeg *.webp *.ico *.xpm);;All Files (*)",
            )
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self._parent,
                "Select App, Binary, AppImage, Script, or Archive",
                start_dir,
                "All Files (*);;AppImages (*.AppImage);;Archives (*.tar.gz *.tgz *.tar.xz *.tar.zst *.zip *.7z);;Scripts (*.sh *.py *.js)",
            )
        result_q.put(chosen or "")


class _ScaleBridge(QObject):
    """Synchronizes QWebEngineView zoom factor with persisted and OS/screen scale."""

    zoom_requested = pyqtSignal(float)

    def __init__(
        self,
        app: QApplication,
        window: QMainWindow,
        view: QWebEngineView,
        get_settings_cb: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(window)
        self._app = app
        self._window = window
        self._view = view
        self._get_settings_cb = get_settings_cb
        self._lock = threading.Lock()
        self._watched_screen: QScreen | None = None
        self._latest_sys_info = self._read_qt_system_scale()
        self._desired_zoom = 1.0

        self.zoom_requested.connect(self._apply_zoom_on_main)
        self._view.loadFinished.connect(self._on_load_finished)

    def _read_qt_system_scale(self) -> dict[str, Any]:
        screen = self._window.screen() or self._app.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else None
        dpi = float(screen.logicalDotsPerInch()) if screen is not None else None
        info = detect_system_scale(qt_dpr=dpr, qt_logical_dpi=dpi)
        info["desktop_runtime"] = True
        return info

    def get_system_scale_info(self) -> dict[str, Any]:
        """Return the latest Qt/OS main scale snapshot safely from any thread."""
        with self._lock:
            return dict(self._latest_sys_info)

    def apply_settings(self, settings: Mapping[str, Any]) -> None:
        """Apply persisted scale settings to QWebEngineView from any thread."""
        sys_info = self.get_system_scale_info()
        resolved = resolve_scale_state(settings, sys_info, desktop_runtime=True)
        factor = float(resolved["effective_scale"])
        with self._lock:
            self._desired_zoom = factor
        self.zoom_requested.emit(factor)

    def apply_initial_zoom(self) -> None:
        """Apply initial zoom before the page first renders."""
        settings = self._get_settings_cb() if self._get_settings_cb else {}
        resolved = resolve_scale_state(settings, self.get_system_scale_info(), desktop_runtime=True)
        factor = float(resolved["effective_scale"])
        with self._lock:
            self._desired_zoom = factor
        self._apply_zoom_on_main(factor)

    def attach_screen_watchers(self) -> None:
        """Listen to monitor changes and DPI/scale updates on the Qt main thread."""
        handle = self._window.windowHandle()
        if handle is not None:
            handle.screenChanged.connect(self._on_screen_changed)
        self._watch_screen(self._window.screen() or self._app.primaryScreen())

    def _watch_screen(self, screen: QScreen | None) -> None:
        if self._watched_screen is screen:
            return
        if self._watched_screen is not None:
            for sig in (
                self._watched_screen.logicalDotsPerInchChanged,
                self._watched_screen.physicalDotsPerInchChanged,
                self._watched_screen.geometryChanged,
            ):
                try:
                    sig.disconnect(self._on_screen_metrics_changed)
                except (TypeError, RuntimeError):
                    pass
        self._watched_screen = screen
        if screen is not None:
            screen.logicalDotsPerInchChanged.connect(self._on_screen_metrics_changed)
            screen.physicalDotsPerInchChanged.connect(self._on_screen_metrics_changed)
            screen.geometryChanged.connect(self._on_screen_metrics_changed)

    def _on_screen_changed(self, screen: QScreen | None) -> None:
        self._watch_screen(screen)
        self._on_screen_metrics_changed()

    def _on_screen_metrics_changed(self, *_args: Any) -> None:
        info = self._read_qt_system_scale()
        with self._lock:
            if info == self._latest_sys_info:
                return
            self._latest_sys_info = info
        settings = self._get_settings_cb() if self._get_settings_cb else {}
        resolved = resolve_scale_state(settings, info, desktop_runtime=True)
        if resolved["mode"] == "auto":
            factor = float(resolved["effective_scale"])
            with self._lock:
                self._desired_zoom = factor
            self._apply_zoom_on_main(factor)
        payload = json.dumps(resolved)
        self._view.page().runJavaScript(
            f"window.archvaultOnSystemScaleChanged && window.archvaultOnSystemScaleChanged({payload});"
        )

    def _on_load_finished(self, _ok: bool) -> None:
        with self._lock:
            factor = self._desired_zoom
        self._apply_zoom_on_main(factor)

    def _apply_zoom_on_main(self, factor: float) -> None:
        if abs(self._view.zoomFactor() - factor) >= 0.005:
            self._view.setZoomFactor(factor)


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


def _compute_window_bounds(screen: QScreen | None) -> tuple[tuple[int, int], tuple[int, int]]:
    """Compute initial and minimum window dimensions scaled to the available display."""
    if screen is None:
        return (1380, 880), (960, 640)
    avail = screen.availableGeometry()
    init_w = min(1380, max(780, int(avail.width() * 0.92)))
    init_h = min(880, max(540, int(avail.height() * 0.92)))
    min_w = min(900, max(640, int(avail.width() * 0.65)))
    min_h = min(580, max(440, int(avail.height() * 0.65)))
    return (init_w, init_h), (min_w, min_h)


def _install_desktop_flag_script(page: QWebEnginePage) -> None:
    """Inject window.__archvaultDesktop before document scripts execute."""
    script = QWebEngineScript()
    script.setName("archvault-desktop-flag")
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(False)
    script.setSourceCode("window.__archvaultDesktop = true;")
    page.scripts().insert(script)


class _ZoomKeyFilter(QObject):
    """Handles Ctrl++/Ctrl+=/Ctrl+-/Ctrl+0 reliably across Wayland/X11 keyboard layouts."""

    def __init__(self, window: QMainWindow, view: _DropWebView) -> None:
        super().__init__(window)
        self._window = window
        self._view = view

    def _classify(self, event: QKeyEvent) -> str | None:
        mods = event.modifiers()
        if not (mods & Qt.KeyboardModifier.ControlModifier):
            return None
        if mods & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            return None
        key = event.key()
        text = event.text()
        if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal) or text in ("+", "="):
            return "in"
        if key in (Qt.Key.Key_Minus, Qt.Key.Key_Underscore) or text in ("-", "_"):
            return "out"
        if key == Qt.Key.Key_0 or text == "0":
            return "reset"
        return None

    def eventFilter(self, obj: QObject | None, event: QEvent | None) -> bool:  # type: ignore[override]
        if obj is None or event is None:
            return False
        etype = event.type()
        if etype not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            return False
        if QApplication.activeModalWidget() is not None:
            return False
        if not obj.isWidgetType() or (obj is not self._window and not self._window.isAncestorOf(obj)):  # type: ignore[arg-type]
            return False
        if not isinstance(event, QKeyEvent):
            return False

        action = self._classify(event)
        if action is None:
            return False

        event.accept()
        if etype == QEvent.Type.KeyPress:
            if action == "in":
                self._view.page().runJavaScript("window.archvaultStepScale && window.archvaultStepScale(0.1);")
            elif action == "out":
                self._view.page().runJavaScript("window.archvaultStepScale && window.archvaultStepScale(-0.1);")
            else:
                self._view.page().runJavaScript("window.archvaultResetScale && window.archvaultResetScale();")
        return True


def _bind_zoom_shortcuts(window: QMainWindow, view: _DropWebView, app: QApplication | None = None) -> _ZoomKeyFilter:
    """Install the Ctrl++/Ctrl+=/Ctrl+-/Ctrl+0 key filter on the application or window."""
    key_filter = _ZoomKeyFilter(window, view)
    target_app = app or QApplication.instance()
    if target_app is not None:
        target_app.installEventFilter(key_filter)
    else:
        window.installEventFilter(key_filter)
    return key_filter


def run_desktop_window(
    url: str,
    port_ready_cb: Callable[[Callable[[str], str]], None] | None = None,
    scale_ready_cb: Callable[[Callable[[], dict[str, Any]], Callable[[Mapping[str, Any]], None]], None] | None = None,
    get_settings_cb: Callable[[], dict[str, Any]] | None = None,
) -> int:
    """Launch the PyQt6 QWebEngineView window pointing at the local ArchVault server."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("ArchVault")
    app.setDesktopFileName("archvault")
    if ICON_PATH.is_file():
        app.setWindowIcon(QIcon(str(ICON_PATH)))

    window = QMainWindow()
    window.setWindowTitle("ArchVault — Arch Linux Package, Curl & Bin Manager")
    (init_w, init_h), (min_w, min_h) = _compute_window_bounds(app.primaryScreen())
    window.resize(init_w, init_h)
    window.setMinimumSize(min_w, min_h)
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
    _install_desktop_flag_script(page)
    view.setPage(page)

    scale_bridge = _ScaleBridge(app, window, view, get_settings_cb=get_settings_cb)
    scale_bridge.apply_initial_zoom()
    if scale_ready_cb is not None:
        scale_ready_cb(scale_bridge.get_system_scale_info, scale_bridge.apply_settings)

    view.setUrl(QUrl(url))
    window.setCentralWidget(view)

    QShortcut(QKeySequence("F5"), window, activated=view.reload)
    QShortcut(QKeySequence("Ctrl+R"), window, activated=view.reload)
    zoom_filter = _bind_zoom_shortcuts(window, view, app=app)

    window.show()
    scale_bridge.attach_screen_watchers()
    try:
        return app.exec()
    finally:
        app.removeEventFilter(zoom_filter)
