"""UI scale normalization, KDE/desktop main scale detection, and effective zoom resolution."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping

MIN_UI_SCALE = 0.70
MAX_UI_SCALE = 2.00
DEFAULT_UI_SCALE = 1.00
DEFAULT_UI_SCALE_MODE = "auto"


def normalize_ui_scale(value: Any, default: float = DEFAULT_UI_SCALE) -> float:
    """Clamp and round a UI scale factor into [MIN_UI_SCALE, MAX_UI_SCALE]."""
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    clamped = max(MIN_UI_SCALE, min(MAX_UI_SCALE, num))
    return round(clamped, 2)


def normalize_ui_scale_mode(value: Any) -> str:
    """Normalize UI scale mode to 'auto' or 'manual'."""
    if isinstance(value, str) and value.strip().lower() == "manual":
        return "manual"
    return DEFAULT_UI_SCALE_MODE


def _read_ini_general_key(path: Path, key: str) -> str | None:
    """Read a key from the [General] section of a KDE config file safely."""
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    in_general = False
    target = key.lower()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_general = line[1:-1].strip().lower() == "general"
            continue
        if in_general and "=" in line:
            k, v = line.split("=", 1)
            if k.strip().lower() == target:
                return v.strip()
    return None


def _parse_kde_font_scale(kdeglobals_path: Path) -> float | None:
    """Infer text scale relative to KDE's 10pt default if [General] font= is customized."""
    raw = _read_ini_general_key(kdeglobals_path, "font")
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) < 2:
        return None
    try:
        pt = float(parts[1])
    except ValueError:
        return None
    if 4.0 <= pt <= 48.0:
        return pt / 10.0
    return None


def _parse_kde_force_dpi(kcmfonts_path: Path) -> float | None:
    """Read KDE forceFontDPI from ~/.config/kcmfonts when explicitly enabled (> 0)."""
    raw = _read_ini_general_key(kcmfonts_path, "forceFontDPI")
    if not raw:
        return None
    try:
        dpi = float(raw)
    except ValueError:
        return None
    if 48.0 <= dpi <= 480.0:
        return dpi / 96.0
    return None


def _parse_kwin_output_scale(kwin_path: Path) -> float | None:
    """Read primary enabled display scale from KDE Plasma 6 kwinoutputconfig.json."""
    if not kwin_path.is_file():
        return None
    try:
        data = json.loads(kwin_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, list):
        return None

    outputs: list[dict[str, Any]] = []
    setups: list[dict[str, Any]] = []
    for block in data:
        if not isinstance(block, dict):
            continue
        name = block.get("name")
        items = block.get("data")
        if not isinstance(items, list):
            continue
        if name == "outputs":
            outputs = [o for o in items if isinstance(o, dict)]
        elif name == "setups":
            setups = [s for s in items if isinstance(s, dict)]

    if not outputs:
        return None

    # Prefer the non-lidClosed setup and lowest priority enabled output
    best_idx: int | None = None
    best_prio = 10**9
    for setup in sorted(setups, key=lambda s: bool(s.get("lidClosed", False))):
        for out_ref in setup.get("outputs") or []:
            if not isinstance(out_ref, dict) or not out_ref.get("enabled", True):
                continue
            idx = out_ref.get("outputIndex")
            prio = int(out_ref.get("priority", 99) or 99)
            if isinstance(idx, int) and 0 <= idx < len(outputs) and prio < best_prio:
                best_prio = prio
                best_idx = idx
        if best_idx is not None:
            break

    candidate = outputs[best_idx] if best_idx is not None else outputs[0]
    try:
        scale = float(candidate.get("scale", 1.0))
    except (TypeError, ValueError):
        return None
    if 0.5 <= scale <= 4.0:
        return scale
    return None


def _parse_env_float(env: Mapping[str, str], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        raw = (env.get(key) or "").strip()
        if not raw:
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        if 0.5 <= val <= 4.0:
            return val
    return None


def _probe_gsettings_text_scale() -> float | None:
    """Query GNOME text-scaling-factor when running under GTK/GNOME desktops."""
    if not shutil.which("gsettings"):
        return None
    try:
        res = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "text-scaling-factor"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    try:
        val = float(res.stdout.strip())
    except ValueError:
        return None
    if 0.5 <= val <= 3.0:
        return val
    return None


def detect_system_scale(
    *,
    qt_dpr: float | None = None,
    qt_logical_dpi: float | None = None,
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    gsettings_text_scale: float | None = None,
    probe_gsettings: bool = False,
) -> dict[str, Any]:
    """Detect the desktop/OS main UI scale and compute ArchVault's auto zoom multiplier.

    Wayland/Qt/Chromium already render 1 CSS px at ``display_scale`` physical pixels
    via ``devicePixelRatio``. ``auto_app_scale`` therefore captures additional OS
    text/font/unscaled-DPI scaling so ArchVault never double-scales on HiDPI displays.
    """
    cfg = config_dir if config_dir is not None else (Path.home() / ".config")
    environ = env if env is not None else os.environ

    display_scale = 1.0
    source = "default"

    if qt_dpr is not None and math.isfinite(qt_dpr) and qt_dpr > 0:
        display_scale = float(qt_dpr)
        source = "qt-screen"
    else:
        env_scale = _parse_env_float(environ, ("QT_SCALE_FACTOR", "GDK_SCALE"))
        if env_scale is not None:
            display_scale = env_scale
            source = "env"
        else:
            kwin_scale = _parse_kwin_output_scale(cfg / "kwinoutputconfig.json")
            if kwin_scale is not None:
                display_scale = kwin_scale
                source = "kwin"

    text_scale = 1.0
    if qt_dpr is not None:
        if (
            abs(display_scale - 1.0) < 0.02
            and qt_logical_dpi is not None
            and math.isfinite(qt_logical_dpi)
            and abs(qt_logical_dpi - 96.0) >= 2.0
        ):
            text_scale *= float(qt_logical_dpi) / 96.0
            source = "qt-dpi"
    else:
        force_dpi = _parse_kde_force_dpi(cfg / "kcmfonts")
        if force_dpi is not None and abs(display_scale - 1.0) < 0.02:
            text_scale *= force_dpi
            source = "kde-dpi" if source == "default" else f"{source}+kde-dpi"

    kde_font_scale = _parse_kde_font_scale(cfg / "kdeglobals")
    if kde_font_scale is not None and abs(kde_font_scale - 1.0) >= 0.02:
        text_scale *= kde_font_scale
        source = "kde-font" if source == "default" else f"{source}+kde-font"
    else:
        gdk_dpi = _parse_env_float(environ, ("GDK_DPI_SCALE",))
        if gdk_dpi is not None and abs(gdk_dpi - 1.0) >= 0.02:
            text_scale *= gdk_dpi
            source = "gdk-dpi" if source == "default" else f"{source}+gdk-dpi"
        else:
            gs = gsettings_text_scale
            if gs is None and probe_gsettings:
                desktop = (environ.get("XDG_CURRENT_DESKTOP") or "").lower()
                if "kde" not in desktop:
                    gs = _probe_gsettings_text_scale()
            if gs is not None and abs(gs - 1.0) >= 0.02:
                text_scale *= float(gs)
                source = "gsettings" if source == "default" else f"{source}+gsettings"

    display_scale = round(max(0.5, min(4.0, display_scale)), 2)
    text_scale = round(max(0.5, min(2.5, text_scale)), 2)
    main_scale = round(max(0.5, min(4.0, display_scale * text_scale)), 2)
    auto_app_scale = normalize_ui_scale(text_scale)

    return {
        "display_scale": display_scale,
        "text_scale": text_scale,
        "main_scale": main_scale,
        "auto_app_scale": auto_app_scale,
        "source": source,
    }


def resolve_scale_state(
    settings: Mapping[str, Any],
    system_info: Mapping[str, Any],
    *,
    desktop_runtime: bool = False,
) -> dict[str, Any]:
    """Combine persisted scale settings with detected system scale info."""
    mode = normalize_ui_scale_mode(settings.get("ui_scale_mode"))
    manual_scale = normalize_ui_scale(settings.get("ui_scale"))
    auto_app_scale = normalize_ui_scale(system_info.get("auto_app_scale", DEFAULT_UI_SCALE))
    effective_scale = auto_app_scale if mode == "auto" else manual_scale

    return {
        "display_scale": float(system_info.get("display_scale", 1.0)),
        "text_scale": float(system_info.get("text_scale", 1.0)),
        "main_scale": float(system_info.get("main_scale", 1.0)),
        "auto_app_scale": auto_app_scale,
        "effective_scale": effective_scale,
        "mode": mode,
        "manual_scale": manual_scale,
        "desktop_runtime": bool(desktop_runtime),
        "source": str(system_info.get("source", "default")),
    }
