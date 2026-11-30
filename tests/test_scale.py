"""Tests for ArchVault UI scale normalization and KDE/desktop main scale detection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from archvault.scale import (
    DEFAULT_UI_SCALE,
    MAX_UI_SCALE,
    MIN_UI_SCALE,
    detect_system_scale,
    normalize_ui_scale,
    normalize_ui_scale_mode,
    resolve_scale_state,
)


def test_normalize_scale_and_mode() -> None:
    assert normalize_ui_scale(1.256) == 1.26
    assert normalize_ui_scale(0.2) == MIN_UI_SCALE
    assert normalize_ui_scale(5.0) == MAX_UI_SCALE
    assert normalize_ui_scale("bad") == DEFAULT_UI_SCALE
    assert normalize_ui_scale(True) == DEFAULT_UI_SCALE
    assert normalize_ui_scale(float("nan")) == DEFAULT_UI_SCALE

    assert normalize_ui_scale_mode("manual") == "manual"
    assert normalize_ui_scale_mode(" MANUAL ") == "manual"
    assert normalize_ui_scale_mode("auto") == "auto"
    assert normalize_ui_scale_mode("unknown") == "auto"


def test_detect_system_scale_qt_hidpi_no_double_scale(tmp_path: Path) -> None:
    # Wayland 150% display scale: Qt/Chromium already apply DPR=1.5, so auto_app_scale stays 1.0
    info = detect_system_scale(qt_dpr=1.5, qt_logical_dpi=96.0, config_dir=tmp_path, env={})
    assert info["display_scale"] == 1.5
    assert info["text_scale"] == 1.0
    assert info["main_scale"] == 1.5
    assert info["auto_app_scale"] == 1.0


def test_detect_system_scale_kde_configs(tmp_path: Path) -> None:
    (tmp_path / "kwinoutputconfig.json").write_text(
        json.dumps(
            [
                {"name": "outputs", "data": [{"scale": 1.25}, {"scale": 2.0}]},
                {
                    "name": "setups",
                    "data": [{"lidClosed": False, "outputs": [{"enabled": True, "outputIndex": 0, "priority": 1}]}],
                },
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "kdeglobals").write_text(
        "[General]\nfont=Noto Sans,12,-1,5,400,0,0,0,0,0,0,0,0,0,0,1\n",
        encoding="utf-8",
    )

    info = detect_system_scale(config_dir=tmp_path, env={})
    assert info["display_scale"] == 1.25
    assert info["text_scale"] == 1.2
    assert info["main_scale"] == 1.5
    assert info["auto_app_scale"] == 1.2

    # Unscaled X11 forceFontDPI=120 when display_scale=1.0
    (tmp_path / "kwinoutputconfig.json").unlink()
    (tmp_path / "kdeglobals").unlink()
    (tmp_path / "kcmfonts").write_text("[General]\nforceFontDPI=120\n", encoding="utf-8")
    dpi_info = detect_system_scale(config_dir=tmp_path, env={})
    assert dpi_info["display_scale"] == 1.0
    assert dpi_info["text_scale"] == 1.25
    assert dpi_info["auto_app_scale"] == 1.25


def test_resolve_scale_state_modes() -> None:
    sys_info = {"display_scale": 1.25, "text_scale": 1.2, "main_scale": 1.5, "auto_app_scale": 1.2, "source": "qt-screen"}
    auto_res = resolve_scale_state({"ui_scale_mode": "auto", "ui_scale": 0.9}, sys_info, desktop_runtime=True)
    assert auto_res["mode"] == "auto"
    assert auto_res["effective_scale"] == 1.2
    assert auto_res["desktop_runtime"] is True

    manual_res = resolve_scale_state({"ui_scale_mode": "manual", "ui_scale": 0.85}, sys_info, desktop_runtime=False)
    assert manual_res["mode"] == "manual"
    assert manual_res["effective_scale"] == 0.85
    assert manual_res["desktop_runtime"] is False


def test_desktop_zoom_shortcuts_cover_shifted_plus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    qt_core = pytest.importorskip("PyQt6.QtCore")
    qt_gui = pytest.importorskip("PyQt6.QtGui")
    qt_widgets = pytest.importorskip("PyQt6.QtWidgets")
    from archvault.desktop_window import _bind_zoom_shortcuts

    app = qt_widgets.QApplication.instance() or qt_widgets.QApplication([])
    win = qt_widgets.QMainWindow()

    class _FakePage:
        def __init__(self) -> None:
            self.scripts: list[str] = []

        def runJavaScript(self, code: str) -> None:
            self.scripts.append(code)

    class _FakeView(qt_widgets.QWidget):
        def __init__(self, parent: qt_widgets.QWidget) -> None:
            super().__init__(parent)
            self._page = _FakePage()

        def page(self) -> _FakePage:
            return self._page

    view = _FakeView(win)
    win.setCentralWidget(view)
    zoom_filter = _bind_zoom_shortcuts(win, view, app=app)  # type: ignore[arg-type]

    try:
        cases = [
            (qt_core.Qt.KeyboardModifier.ControlModifier, qt_core.Qt.Key.Key_Equal, "=", "archvaultStepScale(0.1)"),
            (qt_core.Qt.KeyboardModifier.ControlModifier | qt_core.Qt.KeyboardModifier.ShiftModifier, qt_core.Qt.Key.Key_Plus, "+", "archvaultStepScale(0.1)"),
            (qt_core.Qt.KeyboardModifier.ControlModifier | qt_core.Qt.KeyboardModifier.ShiftModifier, qt_core.Qt.Key.Key_Equal, "+", "archvaultStepScale(0.1)"),
            (qt_core.Qt.KeyboardModifier.ControlModifier | qt_core.Qt.KeyboardModifier.KeypadModifier, qt_core.Qt.Key.Key_Plus, "+", "archvaultStepScale(0.1)"),
            (qt_core.Qt.KeyboardModifier.ControlModifier, qt_core.Qt.Key.Key_Minus, "-", "archvaultStepScale(-0.1)"),
            (qt_core.Qt.KeyboardModifier.ControlModifier, qt_core.Qt.Key.Key_0, "0", "archvaultResetScale()"),
        ]
        for mods, key, txt, expected in cases:
            view._page.scripts.clear()
            ov = qt_gui.QKeyEvent(qt_core.QEvent.Type.ShortcutOverride, key, mods, txt)
            kp = qt_gui.QKeyEvent(qt_core.QEvent.Type.KeyPress, key, mods, txt)
            assert zoom_filter.eventFilter(view, ov) is True
            assert view._page.scripts == []
            assert zoom_filter.eventFilter(view, kp) is True
            assert view._page.scripts == [f"window.{expected.split('(')[0]} && window.{expected};"]

        other = qt_gui.QKeyEvent(
            qt_core.QEvent.Type.KeyPress,
            qt_core.Qt.Key.Key_C,
            qt_core.Qt.KeyboardModifier.ControlModifier,
            "c",
        )
        assert zoom_filter.eventFilter(view, other) is False
    finally:
        app.removeEventFilter(zoom_filter)
        win.close()
