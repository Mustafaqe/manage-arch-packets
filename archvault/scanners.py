"""Multi-source inventory & history scanners for ArchVault."""

from __future__ import annotations

import configparser
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Database

PACMAN_LOG_PATH = Path("/var/log/pacman.log")

_PACMAN_LOG_RE = re.compile(
    r"^\[(?P<ts>[^\]]+)\]\s+\[(?P<tag>ALPM|PACMAN)\]\s+(?P<msg>.+)$"
)
_ALPM_ACTION_RE = re.compile(
    r"^(?P<action>installed|upgraded|removed|reinstalled|downgraded)\s+"
    r"(?P<name>\S+)\s+\((?P<ver>[^)]+)\)$"
)
_PACMAN_RUN_RE = re.compile(r"^Running\s+'(?P<cmd>.*)'$")

# Rustup proxy binaries installed by rustup itself, not `cargo install` crates
_RUSTUP_PROXIES = {
    "cargo",
    "cargo-clippy",
    "cargo-fmt",
    "cargo-miri",
    "clippy-driver",
    "rls",
    "rust-analyzer",
    "rustc",
    "rustdoc",
    "rustfmt",
    "rust-gdb",
    "rust-gdbgui",
    "rust-lldb",
    "rustup",
}

_BIN_CACHE: dict[str, Any] = {}
_LOG_CACHE: dict[str, Any] = {"mtime": None, "size": None, "data": None}


def parse_human_size(text: str) -> int:
    """Convert size strings like '441.9 MB', '3.3 GiB', '10.15 MiB' to integer bytes."""
    if not text:
        return 0
    cleaned = text.replace("\xa0", " ").strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE]?i?B)$", cleaned, re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    multipliers = {
        "b": 1,
        "kb": 1000,
        "mb": 1000**2,
        "gb": 1000**3,
        "tb": 1000**4,
        "kib": 1024,
        "mib": 1024**2,
        "gib": 1024**3,
        "tib": 1024**4,
    }
    return int(val * multipliers.get(unit, 1))


def dir_size_bytes(path: Path, max_entries: int = 12000) -> int:
    """Safely sum file sizes inside a directory or single file without following symlinks."""
    try:
        if path.is_symlink():
            target = path.resolve()
            if target.exists() and target.is_file():
                return target.stat().st_size
            return 0
        if path.is_file():
            return path.stat().st_size
        if not path.is_dir():
            return 0
    except OSError:
        return 0

    total = 0
    count = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    count += 1
                    if count > max_entries:
                        return total
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def detect_file_kind(path: Path) -> str:
    """Identify binary/script/AppImage/symlink kind via header bytes & extension."""
    try:
        if path.is_symlink():
            target = os.readlink(path)
            resolved = path.resolve()
            if not resolved.exists():
                return "broken-symlink"
            if target.endswith(".AppImage") or resolved.name.lower().endswith(".appimage"):
                return "appimage-symlink"
            return "symlink"
        if not path.exists():
            return "missing"
        if path.is_dir():
            return "directory"
        lower = path.name.lower()
        if lower.endswith(".appimage"):
            return "appimage"
        with path.open("rb") as f:
            head = f.read(64)
        if head.startswith(b"\x7fELF"):
            # AppImages are ELF binaries with AI\x02 magic around offset 8
            if len(head) >= 11 and head[8:11] == b"AI\x02":
                return "appimage"
            return "elf"
        if head.startswith(b"#!"):
            first_line = head.split(b"\n", 1)[0].decode("utf-8", errors="ignore").lower()
            if "python" in first_line:
                return "python-script"
            if "node" in first_line or "bun" in first_line or "deno" in first_line:
                return "js-script"
            return "shell-script"
        if lower.endswith(".sh"):
            return "shell-script"
        if lower.endswith(".py"):
            return "python-script"
        if lower.endswith(".js") or lower.endswith(".mjs"):
            return "js-script"
        return "file"
    except OSError:
        return "unreadable"


def _ts_to_iso(ts: int | float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OSError, ValueError):
        return ""


def _get_path_dirs() -> set[str]:
    env_path = os.environ.get("PATH", "")
    dirs = {str(Path(p).expanduser().resolve()) for p in env_path.split(":") if p}
    # Also include ~/.local/bin if configured in shell rc files
    dirs.add(str((Path.home() / ".local" / "bin").resolve()))
    return dirs


def scan_pacman_and_aur() -> list[dict[str, Any]]:
    """Scan installed Pacman official repo and Yay/AUR packages via pyalpm (with CLI fallback)."""
    yay_cache = Path.home() / ".cache" / "yay"
    yay_dirs = {p.name for p in yay_cache.iterdir()} if yay_cache.is_dir() else set()

    try:
        import pycman.config  # type: ignore

        handle = pycman.config.init_with_config("/etc/pacman.conf")
        localdb = handle.get_localdb()
        sync_repo: dict[str, str] = {}
        for db in handle.get_syncdbs():
            for sp in db.pkgcache:
                sync_repo.setdefault(sp.name, db.name)

        items: list[dict[str, Any]] = []
        for pkg in localdb.pkgcache:
            repo = sync_repo.get(pkg.name)
            is_foreign = repo is None
            req_by = list(pkg.compute_requiredby())
            opt_for = list(pkg.compute_optionalfor())
            is_orphan = pkg.reason == 1 and not req_by and not opt_for

            bins: list[str] = []
            desktop_files: list[str] = []
            for fpath, _, _ in pkg.files:
                if fpath.endswith("/"):
                    continue
                if fpath.startswith(("usr/bin/", "usr/local/bin/")):
                    bins.append("/" + fpath)
                elif fpath.startswith("usr/share/applications/") and fpath.endswith(".desktop"):
                    desktop_files.append("/" + fpath)

            if is_foreign:
                source = "aur"
                source_label = "AUR (Yay)" if pkg.name in yay_dirs else "AUR / Foreign"
                category = "AUR / Yay"
            else:
                source = "pacman"
                source_label = repo or "pacman"
                category = "Pacman"

            reason = "orphan" if is_orphan else ("dependency" if pkg.reason == 1 else "explicit")
            health = "warning" if is_orphan else "ok"
            health_reason = "Orphaned dependency (no package requires this)" if is_orphan else ""

            items.append(
                {
                    "id": f"{source}:{pkg.name}",
                    "name": pkg.name,
                    "version": pkg.version,
                    "source": source,
                    "source_label": source_label,
                    "category": category,
                    "description": pkg.desc or "",
                    "size_bytes": int(pkg.isize or 0),
                    "install_date": _ts_to_iso(pkg.installdate),
                    "install_reason": reason,
                    "bins": bins,
                    "health": health,
                    "health_reason": health_reason,
                    "can_uninstall": True,
                    "can_put_in_bin": False,
                    "primary_exec_path": bins[0] if bins else "",
                    "details": {
                        "repo": repo or "foreign",
                        "is_foreign": is_foreign,
                        "is_orphan": is_orphan,
                        "in_yay_cache": pkg.name in yay_dirs,
                        "url": pkg.url or "",
                        "licenses": list(pkg.licenses or []),
                        "groups": list(pkg.groups or []),
                        "packager": pkg.packager or "",
                        "depends": [d.split("<")[0].split(">")[0].split("=")[0] for d in (pkg.depends or [])],
                        "optdepends": list(pkg.optdepends or []),
                        "required_by": req_by,
                        "optional_for": opt_for,
                        "desktop_files": desktop_files,
                        "file_count": len(pkg.files),
                    },
                }
            )
        return items
    except Exception:
        return _scan_pacman_cli_fallback(yay_dirs)


def _scan_pacman_cli_fallback(yay_dirs: set[str]) -> list[dict[str, Any]]:
    """Fallback Pacman/AUR scanner using `pacman -Qi` and `pacman -Qqm`/`-Qdtq`."""
    env = dict(os.environ, LC_ALL="C")
    qi = subprocess.run(["pacman", "-Qi"], env=env, capture_output=True, text=True, check=False)
    if qi.returncode != 0:
        return []
    qm = set(subprocess.run(["pacman", "-Qqm"], env=env, capture_output=True, text=True, check=False).stdout.split())
    qd = set(subprocess.run(["pacman", "-Qdtq"], env=env, capture_output=True, text=True, check=False).stdout.split())

    items: list[dict[str, Any]] = []
    for block in qi.stdout.strip().split("\n\n"):
        meta: dict[str, str] = {}
        last_key = ""
        for line in block.splitlines():
            if " : " in line and not line.startswith(" "):
                k, v = line.split(" : ", 1)
                last_key = k.strip()
                meta[last_key] = v.strip()
            elif last_key:
                meta[last_key] = (meta[last_key] + " " + line.strip()).strip()

        name = meta.get("Name", "")
        if not name:
            continue
        is_foreign = name in qm
        is_orphan = name in qd
        repo = meta.get("Installed From", "None")
        source = "aur" if is_foreign else "pacman"
        source_label = ("AUR (Yay)" if name in yay_dirs else "AUR / Foreign") if is_foreign else (repo if repo != "None" else "pacman")
        reason_raw = meta.get("Install Reason", "")
        reason = "orphan" if is_orphan else ("dependency" if "dependency" in reason_raw.lower() else "explicit")
        deps = [d for d in meta.get("Depends On", "").split() if d != "None"]
        req_by = [d for d in meta.get("Required By", "").split() if d != "None"]
        opt_for = [d for d in meta.get("Optional For", "").split() if d != "None"]

        items.append(
            {
                "id": f"{source}:{name}",
                "name": name,
                "version": meta.get("Version", ""),
                "source": source,
                "source_label": source_label,
                "category": "AUR / Yay" if is_foreign else "Pacman",
                "description": meta.get("Description", ""),
                "size_bytes": parse_human_size(meta.get("Installed Size", "")),
                "install_date": meta.get("Install Date", ""),
                "install_reason": reason,
                "bins": [],
                "health": "warning" if is_orphan else "ok",
                "health_reason": "Orphaned dependency (no package requires this)" if is_orphan else "",
                "can_uninstall": True,
                "can_put_in_bin": False,
                "primary_exec_path": "",
                "details": {
                    "repo": repo,
                    "is_foreign": is_foreign,
                    "is_orphan": is_orphan,
                    "in_yay_cache": name in yay_dirs,
                    "url": meta.get("URL", ""),
                    "licenses": meta.get("Licenses", "").split(),
                    "groups": [] if meta.get("Groups", "None") == "None" else meta.get("Groups", "").split(),
                    "packager": meta.get("Packager", ""),
                    "depends": deps,
                    "required_by": req_by,
                    "optional_for": opt_for,
                    "desktop_files": [],
                },
            }
        )
    return items


def scan_flatpak() -> list[dict[str, Any]]:
    """Scan installed Flatpak applications."""
    if not shutil.which("flatpak"):
        return []
    res = subprocess.run(
        [
            "flatpak",
            "list",
            "--app",
            "--columns=name,application,version,branch,origin,installation,size",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return []

    items: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        cols = line.split("\t")
        while len(cols) < 7:
            cols.append("")
        name, app_id, ver, branch, origin, installation, size_str = [c.strip() for c in cols[:7]]
        if not app_id:
            continue
        items.append(
            {
                "id": f"flatpak:{app_id}",
                "name": name or app_id,
                "version": ver or branch,
                "source": "flatpak",
                "source_label": f"Flatpak ({installation or 'system'})",
                "category": "Flatpak",
                "description": f"{app_id} via {origin or 'flathub'}",
                "size_bytes": parse_human_size(size_str),
                "install_date": "",
                "install_reason": installation or "system",
                "bins": [app_id],
                "health": "ok",
                "health_reason": "",
                "can_uninstall": True,
                "can_put_in_bin": False,
                "primary_exec_path": "",
                "details": {
                    "app_id": app_id,
                    "branch": branch,
                    "origin": origin,
                    "installation": installation or "system",
                    "size_display": size_str.replace("\xa0", " "),
                },
            }
        )
    return items


def scan_cargo() -> list[dict[str, Any]]:
    """Scan user-installed Cargo crates (~/.cargo/.crates2.json) and toolchain binaries."""
    cargo_dir = Path.home() / ".cargo"
    crates_file = cargo_dir / ".crates2.json"
    cargo_bin = cargo_dir / "bin"
    items: list[dict[str, Any]] = []
    covered_bins: set[str] = set()

    if crates_file.is_file():
        try:
            raw = json.loads(crates_file.read_text(encoding="utf-8"))
            installs = raw.get("installs", {})
            for key, info in installs.items():
                parts = key.split(" ", 2)
                crate_name = parts[0]
                version = parts[1] if len(parts) > 1 else ""
                bins = info.get("bins", [])
                bin_paths = [str(cargo_bin / b) for b in bins if (cargo_bin / b).exists()]
                covered_bins.update(bins)
                size_bytes = sum(dir_size_bytes(Path(bp)) for bp in bin_paths)
                items.append(
                    {
                        "id": f"cargo:{crate_name}",
                        "name": crate_name,
                        "version": version,
                        "source": "cargo",
                        "source_label": "Cargo",
                        "category": "Toolchains",
                        "description": f"Rust crate installed via cargo ({', '.join(bins)})",
                        "size_bytes": size_bytes,
                        "install_date": "",
                        "install_reason": "explicit",
                        "bins": bin_paths,
                        "health": "ok" if bin_paths else "warning",
                        "health_reason": "" if bin_paths else "Binary missing in ~/.cargo/bin",
                        "can_uninstall": True,
                        "can_put_in_bin": bool(bin_paths),
                        "primary_exec_path": bin_paths[0] if bin_paths else "",
                        "details": {
                            "crate": crate_name,
                            "features": info.get("features", []),
                            "target": info.get("target", ""),
                            "bin_names": bins,
                        },
                    }
                )
        except (OSError, json.JSONDecodeError):
            pass

    if cargo_bin.is_dir():
        for entry in sorted(cargo_bin.iterdir()):
            if entry.name in covered_bins or entry.name in _RUSTUP_PROXIES:
                continue
            items.append(
                {
                    "id": f"cargo-bin:{entry.name}",
                    "name": entry.name,
                    "version": "",
                    "source": "cargo",
                    "source_label": "Cargo bin",
                    "category": "Toolchains",
                    "description": f"Standalone binary in ~/.cargo/bin",
                    "size_bytes": dir_size_bytes(entry),
                    "install_date": _ts_to_iso(entry.stat().st_mtime) if entry.exists() else "",
                    "install_reason": "user",
                    "bins": [str(entry)],
                    "health": "ok",
                    "health_reason": "",
                    "can_uninstall": True,
                    "can_put_in_bin": True,
                    "primary_exec_path": str(entry),
                    "details": {"bin_names": [entry.name], "standalone": True},
                }
            )
    return items


def scan_uv() -> list[dict[str, Any]]:
    """Scan uv-managed Python CLI tools."""
    uv_tools_dir = Path.home() / ".local" / "share" / "uv" / "tools"
    if not uv_tools_dir.is_dir():
        return []

    versions: dict[str, tuple[str, list[str]]] = {}
    if shutil.which("uv"):
        res = subprocess.run(["uv", "tool", "list"], capture_output=True, text=True, check=False)
        current: str | None = None
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            if not line.startswith("-") and not line.startswith(" "):
                parts = line.strip().split()
                if parts:
                    current = parts[0]
                    ver = parts[1].lstrip("v") if len(parts) > 1 else ""
                    versions[current] = (ver, [])
            elif line.strip().startswith("- ") and current:
                versions[current][1].append(line.strip()[2:].strip())

    items: list[dict[str, Any]] = []
    local_bin = Path.home() / ".local" / "bin"
    for tool_dir in sorted(uv_tools_dir.iterdir()):
        if not tool_dir.is_dir() or tool_dir.name.startswith("."):
            continue
        name = tool_dir.name
        ver, cmds = versions.get(name, ("", []))
        bin_paths = [str(local_bin / c) for c in cmds if (local_bin / c).exists()]
        py_bin = tool_dir / "bin" / "python"
        broken = py_bin.is_symlink() and not py_bin.exists()
        items.append(
            {
                "id": f"uv:{name}",
                "name": name,
                "version": ver,
                "source": "uv",
                "source_label": "uv tool",
                "category": "Toolchains",
                "description": f"uv Python tool (commands: {', '.join(cmds) or name})",
                "size_bytes": dir_size_bytes(tool_dir),
                "install_date": _ts_to_iso(tool_dir.stat().st_mtime),
                "install_reason": "explicit",
                "bins": bin_paths,
                "health": "broken" if broken else "ok",
                "health_reason": "Broken Python interpreter symlink in uv tool venv" if broken else "",
                "can_uninstall": True,
                "can_put_in_bin": False,
                "primary_exec_path": bin_paths[0] if bin_paths else "",
                "details": {"tool_dir": str(tool_dir), "commands": cmds},
            }
        )
    return items


def scan_pipx() -> list[dict[str, Any]]:
    """Scan pipx virtual environments, including broken Python-version venvs."""
    venvs_dir = Path.home() / ".local" / "share" / "pipx" / "venvs"
    if not venvs_dir.is_dir():
        return []

    items: list[dict[str, Any]] = []
    local_bin = Path.home() / ".local" / "bin"
    for venv_dir in sorted(venvs_dir.iterdir()):
        if not venv_dir.is_dir() or venv_dir.name.startswith("."):
            continue
        name = venv_dir.name
        meta_path = venv_dir / "pipx_metadata.json"
        version = ""
        apps: list[str] = []
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                main_pkg = meta.get("main_package", {})
                version = main_pkg.get("package_version", "")
                apps = main_pkg.get("apps", [])
            except (OSError, json.JSONDecodeError):
                pass

        py_link = venv_dir / "bin" / "python"
        broken_reason = ""
        if py_link.is_symlink() and not py_link.exists():
            broken_reason = f"Missing Python interpreter: {os.readlink(py_link)} (run `pipx reinstall-all`)"
        elif not py_link.exists():
            broken_reason = "Missing Python interpreter inside pipx venv"

        bin_paths = [str(local_bin / a) for a in apps if (local_bin / a).exists() or (local_bin / a).is_symlink()]
        items.append(
            {
                "id": f"pipx:{name}",
                "name": name,
                "version": version,
                "source": "pipx",
                "source_label": "pipx",
                "category": "Toolchains",
                "description": f"pipx CLI environment ({', '.join(apps) or name})",
                "size_bytes": dir_size_bytes(venv_dir),
                "install_date": _ts_to_iso(venv_dir.stat().st_mtime),
                "install_reason": "explicit",
                "bins": bin_paths,
                "health": "broken" if broken_reason else "ok",
                "health_reason": broken_reason,
                "can_uninstall": True,
                "can_put_in_bin": False,
                "primary_exec_path": bin_paths[0] if bin_paths else "",
                "details": {"venv_dir": str(venv_dir), "apps": apps},
            }
        )
    return items


def scan_npm() -> list[dict[str, Any]]:
    """Scan globally installed npm packages."""
    if not shutil.which("npm"):
        return []
    res = subprocess.run(
        ["npm", "list", "-g", "--depth=0", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if not res.stdout.strip():
        return []
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []

    deps = data.get("dependencies", {})
    prefix_res = subprocess.run(["npm", "prefix", "-g"], capture_output=True, text=True, check=False)
    node_modules = Path(prefix_res.stdout.strip()) / "lib" / "node_modules" if prefix_res.returncode == 0 else None

    items: list[dict[str, Any]] = []
    for pkg_name, info in sorted(deps.items()):
        version = info.get("version", "") if isinstance(info, dict) else ""
        pkg_dir = node_modules / pkg_name if node_modules else None
        size_bytes = dir_size_bytes(pkg_dir) if pkg_dir and pkg_dir.exists() else 0
        bins: list[str] = []
        if pkg_dir and (pkg_dir / "package.json").is_file():
            try:
                pjson = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
                bin_field = pjson.get("bin")
                if isinstance(bin_field, str):
                    bins = [pkg_name.split("/")[-1]]
                elif isinstance(bin_field, dict):
                    bins = list(bin_field.keys())
            except (OSError, json.JSONDecodeError):
                pass
        items.append(
            {
                "id": f"npm:{pkg_name}",
                "name": pkg_name,
                "version": version,
                "source": "npm",
                "source_label": "npm global",
                "category": "Toolchains",
                "description": f"Global npm package ({', '.join(bins) or pkg_name})",
                "size_bytes": size_bytes,
                "install_date": "",
                "install_reason": "explicit",
                "bins": bins,
                "health": "ok",
                "health_reason": "",
                "can_uninstall": True,
                "can_put_in_bin": False,
                "primary_exec_path": "",
                "details": {"pkg_dir": str(pkg_dir) if pkg_dir else "", "bin_names": bins},
            }
        )
    return items


def scan_go() -> list[dict[str, Any]]:
    """Scan Go binaries in ~/go/bin using `go version -m` for module & version details."""
    go_bin = Path.home() / "go" / "bin"
    if not go_bin.is_dir():
        return []
    entries = sorted([p for p in go_bin.iterdir() if p.is_file()])
    if not entries:
        return []

    mod_info: dict[str, tuple[str, str]] = {}
    if shutil.which("go"):
        res = subprocess.run(
            ["go", "version", "-m", *[str(e) for e in entries]],
            capture_output=True,
            text=True,
            check=False,
        )
        cur_file = ""
        for line in res.stdout.splitlines():
            if not line.startswith("\t") and ":" in line:
                cur_file = line.split(":", 1)[0].strip()
            elif cur_file and line.startswith("\tmod\t"):
                parts = line.split("\t")
                if len(parts) >= 4:
                    mod_info[cur_file] = (parts[2], parts[3])

    items: list[dict[str, Any]] = []
    local_bin = Path.home() / ".local" / "bin"
    for entry in entries:
        mod_path, ver = mod_info.get(str(entry), ("", ""))
        linked = (local_bin / entry.name).exists()
        items.append(
            {
                "id": f"go:{entry.name}",
                "name": entry.name,
                "version": ver,
                "source": "go",
                "source_label": "Go bin",
                "category": "Toolchains",
                "description": mod_path or "Go compiled binary in ~/go/bin",
                "size_bytes": entry.stat().st_size,
                "install_date": _ts_to_iso(entry.stat().st_mtime),
                "install_reason": "user",
                "bins": [str(entry)],
                "health": "ok",
                "health_reason": "",
                "can_uninstall": True,
                "can_put_in_bin": not linked,
                "primary_exec_path": str(entry),
                "details": {
                    "module": mod_path,
                    "path": str(entry),
                    "linked_in_local_bin": linked,
                },
            }
        )
    return items


def _desktop_exec_map() -> dict[str, list[dict[str, str]]]:
    """Map executable paths/names to user .desktop entries."""
    apps_dir = Path.home() / ".local" / "share" / "applications"
    mapping: dict[str, list[dict[str, str]]] = {}
    if not apps_dir.is_dir():
        return mapping
    for dfile in apps_dir.glob("*.desktop"):
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(dfile, encoding="utf-8")
            if "Desktop Entry" not in cp:
                continue
            entry = cp["Desktop Entry"]
            exec_cmd = entry.get("Exec", "")
            name = entry.get("Name", dfile.stem)
            icon = entry.get("Icon", "")
            if not exec_cmd:
                continue
            first = shlex.split(exec_cmd)[0]
            info = {"desktop_file": str(dfile), "name": name, "exec": exec_cmd, "icon": icon}
            mapping.setdefault(first, []).append(info)
            mapping.setdefault(Path(first).name, []).append(info)
        except Exception:
            continue
    return mapping


def _infer_bin_owner(path: Path, kind: str, tracked_by_bin: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """Identify what manages an entry inside ~/.local/bin or /usr/local/bin."""
    resolved_str = ""
    try:
        resolved_str = str(path.resolve())
    except OSError:
        resolved_str = ""
    if str(path) in tracked_by_bin:
        t = tracked_by_bin[str(path)]
        return f"ArchVault ({t['source_type']})", t.get("source_url") or t.get("install_method", "")
    if "uv/tools/" in resolved_str:
        return "uv tool", resolved_str
    if "pipx/venvs/" in resolved_str:
        return "pipx", resolved_str
    if ".local/opt/" in resolved_str:
        return "~/.local/opt", resolved_str
    if "/opt/" in resolved_str:
        return "/opt", resolved_str
    if "appimage" in kind:
        return "AppImage", str(path)
    return "Manual / Direct", resolved_str or str(path)


def scan_bin_folders(db: Database, custom_dirs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Scan ~/.local/bin, /usr/local/bin, and custom bin folders."""
    path_dirs = _get_path_dirs()
    tracked_list = db.list_tracked_apps(include_removed=False)
    tracked_by_bin = {t["bin_path"]: t for t in reversed(tracked_list)}
    desktop_map = _desktop_exec_map()

    scan_targets: list[tuple[str, Path, str]] = [
        ("local-bin", Path.home() / ".local" / "bin", "~/.local/bin"),
        ("usr-local-bin", Path("/usr/local/bin"), "/usr/local/bin"),
    ]
    for cs in (custom_dirs or []):
        if cs.get("kind") == "bin_dir":
            scan_targets.append((f"custom:{cs['id']}", Path(cs["path"]), cs["label"]))

    items: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for folder_key, folder, label in scan_targets:
        if not folder.is_dir():
            continue
        on_path = str(folder.resolve()) in path_dirs
        for entry in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            if str(entry) in seen_paths or entry.is_dir():
                continue
            seen_paths.add(str(entry))
            kind = detect_file_kind(entry)
            is_exec = os.access(entry, os.X_OK) if kind != "broken-symlink" else False
            tracked = tracked_by_bin.get(str(entry))
            owner, target = _infer_bin_owner(entry, kind, tracked_by_bin)
            try:
                st = entry.lstat()
                mtime = _ts_to_iso(st.st_mtime)
            except OSError:
                mtime = ""
            size_bytes = dir_size_bytes(entry)
            if tracked and tracked.get("opt_dir") and Path(tracked["opt_dir"]).is_dir():
                size_bytes = max(size_bytes, dir_size_bytes(Path(tracked["opt_dir"])))

            desktops_raw = (
                desktop_map.get(str(entry), [])
                + (desktop_map.get(target, []) if target else [])
                + desktop_map.get(entry.name, [])
            )
            desktops: list[dict[str, str]] = []
            seen_desktops: set[str] = set()
            for d_info in desktops_raw:
                df = d_info.get("desktop_file", "")
                if df and df not in seen_desktops:
                    seen_desktops.add(df)
                    desktops.append(d_info)

            tracked_icon = (tracked.get("icon") or "").strip() if tracked else ""
            desktop_icon = next(
                (d.get("icon", "").strip() for d in desktops if d.get("icon", "").strip() and d.get("icon", "").strip() != "application-x-executable"),
                "",
            )
            if not desktop_icon:
                desktop_icon = next((d.get("icon", "").strip() for d in desktops if d.get("icon", "").strip()), "")
            effective_icon = tracked_icon or desktop_icon
            has_custom_icon = bool(effective_icon and effective_icon != "application-x-executable")
            health = "ok"
            health_reason = ""
            if kind == "broken-symlink":
                health = "broken"
                health_reason = f"Broken symlink pointing to missing target: {os.readlink(entry)}"
            elif not is_exec and not entry.name.endswith((".js", ".py", ".txt", ".md")):
                health = "warning"
                health_reason = "Missing executable (+x) permission"
            elif not on_path:
                health = "warning"
                health_reason = f"Directory {folder} is not currently in PATH"

            desc = f"{kind} in {label}"
            if owner != "Manual / Direct":
                desc = f"{kind} managed via {owner}"
            if tracked and tracked.get("source_url"):
                desc += f" · {tracked['source_url']}"

            items.append(
                {
                    "id": f"bin:{entry}",
                    "name": entry.name,
                    "version": tracked.get("version", "") if tracked else "",
                    "source": "bin",
                    "source_label": label,
                    "category": "Bin & AppImages",
                    "description": desc,
                    "size_bytes": size_bytes,
                    "install_date": tracked["installed_at"] if tracked else mtime,
                    "install_reason": "tracked" if tracked else "untracked",
                    "bins": [str(entry)],
                    "health": health,
                    "health_reason": health_reason,
                    "can_uninstall": True,
                    "can_put_in_bin": str(folder) != str(Path.home() / ".local" / "bin"),
                    "primary_exec_path": str(entry),
                    "details": {
                        "bin_path": str(entry),
                        "bin_dir": str(folder),
                        "folder_key": folder_key,
                        "kind": kind,
                        "is_symlink": entry.is_symlink(),
                        "symlink_target": os.readlink(entry) if entry.is_symlink() else "",
                        "resolved_target": target,
                        "is_executable": is_exec,
                        "on_path": on_path,
                        "owner": owner,
                        "tracked_id": tracked["id"] if tracked else None,
                        "source_url": tracked.get("source_url", "") if tracked else "",
                        "sha256": tracked.get("sha256", "") if tracked else "",
                        "opt_dir": tracked.get("opt_dir", "") if tracked else "",
                        "desktop_files": [d["desktop_file"] for d in desktops],
                        "desktop_entries": desktops,
                        "icon": effective_icon,
                        "has_custom_icon": has_custom_icon,
                    },
                }
            )
    return items


def scan_opt_and_desktop(
    pacman_desktops: set[str],
    bin_resolved_targets: set[str],
    custom_dirs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Scan ~/.local/opt, /opt, custom app dirs, and user .desktop entries."""
    items: list[dict[str, Any]] = []

    opt_roots = [
        ("local-opt", Path.home() / ".local" / "opt", "~/.local/opt"),
        ("sys-opt", Path("/opt"), "/opt"),
    ]
    for cs in (custom_dirs or []):
        if cs.get("kind") != "bin_dir":
            opt_roots.append((f"custom-opt:{cs['id']}", Path(cs["path"]), cs["label"]))

    for _, root, label in opt_roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            cand_exec = _find_primary_executable(entry)
            already_in_bin = bool(cand_exec and str(Path(cand_exec).resolve()) in bin_resolved_targets)
            try:
                mtime = _ts_to_iso(entry.stat().st_mtime)
            except OSError:
                mtime = ""
            items.append(
                {
                    "id": f"opt:{entry}",
                    "name": entry.name,
                    "version": "",
                    "source": "opt",
                    "source_label": label,
                    "category": "Opt & Desktop",
                    "description": f"Installed directory/app in {entry}",
                    "size_bytes": dir_size_bytes(entry),
                    "install_date": mtime,
                    "install_reason": "user" if str(root).startswith(str(Path.home())) else "system",
                    "bins": [cand_exec] if cand_exec else [],
                    "health": "ok",
                    "health_reason": "",
                    "can_uninstall": str(root).startswith(str(Path.home())),
                    "can_put_in_bin": bool(cand_exec and not already_in_bin),
                    "primary_exec_path": cand_exec or "",
                    "details": {
                        "path": str(entry),
                        "already_in_bin": already_in_bin,
                        "exec_candidate": cand_exec or "",
                    },
                }
            )

    apps_dir = Path.home() / ".local" / "share" / "applications"
    if apps_dir.is_dir():
        for dfile in sorted(apps_dir.glob("*.desktop"), key=lambda p: p.name.lower()):
            if str(dfile) in pacman_desktops:
                continue
            cp = configparser.ConfigParser(interpolation=None)
            try:
                cp.read(dfile, encoding="utf-8")
                if "Desktop Entry" not in cp:
                    continue
                de = cp["Desktop Entry"]
                if de.get("NoDisplay", "").lower() == "true":
                    continue
                exec_raw = de.get("Exec", "").strip()
                if not exec_raw:
                    continue
                exec_tok = shlex.split(exec_raw)[0]
                exec_path = shutil.which(exec_tok) or exec_tok
                is_local_file = os.path.isfile(exec_path)
                in_bin = exec_tok in {"~/.local/bin", "/usr/local/bin"} or (
                    is_local_file and str(Path(exec_path).resolve()) in bin_resolved_targets
                )
                items.append(
                    {
                        "id": f"desktop:{dfile.name}",
                        "name": de.get("Name", dfile.stem),
                        "version": de.get("Version", ""),
                        "source": "desktop",
                        "source_label": ".desktop app",
                        "category": "Opt & Desktop",
                        "description": de.get("Comment") or exec_raw,
                        "size_bytes": Path(exec_path).stat().st_size if is_local_file else dfile.stat().st_size,
                        "install_date": _ts_to_iso(dfile.stat().st_mtime),
                        "install_reason": "user",
                        "bins": [exec_path] if is_local_file else [],
                        "health": "ok" if (is_local_file or shutil.which(exec_tok)) else "warning",
                        "health_reason": "" if (is_local_file or shutil.which(exec_tok)) else f"Executable not found: {exec_tok}",
                        "can_uninstall": True,
                        "can_put_in_bin": is_local_file and not in_bin and not exec_path.startswith("/usr/bin/"),
                        "primary_exec_path": exec_path if is_local_file else "",
                        "details": {
                            "desktop_file": str(dfile),
                            "exec": exec_raw,
                            "icon": de.get("Icon", ""),
                            "categories": de.get("Categories", ""),
                        },
                    }
                )
            except Exception:
                continue
    return items


def _find_primary_executable(entry: Path) -> str:
    """Find the likeliest main executable inside a folder or file."""
    if entry.is_file():
        return str(entry) if os.access(entry, os.X_OK) else ""
    if not entry.is_dir():
        return ""
    # Prefer <dir>/bin/* first, then top-level executables matching dir name
    candidates: list[Path] = []
    for sub in [entry / "bin", entry]:
        if sub.is_dir():
            try:
                for p in sorted(sub.iterdir()):
                    if p.is_file() and os.access(p, os.X_OK) and not p.name.endswith((".so", ".dll", ".txt", ".md")):
                        candidates.append(p)
            except OSError:
                pass
    if not candidates:
        return ""
    dir_stem = entry.name.split("-")[0].lower()
    for c in candidates:
        if c.stem.lower() == dir_stem or c.stem.lower() == entry.name.lower():
            return str(c)
    return str(candidates[0])


def parse_pacman_history(limit: int = 1200) -> dict[str, Any]:
    """Parse /var/log/pacman.log with mtime/size caching for fast history & charts."""
    if not PACMAN_LOG_PATH.is_file():
        return {"events": [], "daily_counts": [], "totals": {"installed": 0, "upgraded": 0, "removed": 0}}
    st = PACMAN_LOG_PATH.stat()
    if _LOG_CACHE["mtime"] == st.st_mtime and _LOG_CACHE["size"] == st.st_size and _LOG_CACHE["data"]:
        cached = _LOG_CACHE["data"]
        return {
            "events": cached["events"][:limit],
            "daily_counts": cached["daily_counts"],
            "totals": cached["totals"],
        }

    events: list[dict[str, Any]] = []
    daily: dict[str, dict[str, int]] = {}
    totals = {"installed": 0, "upgraded": 0, "removed": 0}
    last_cmd = ""

    with PACMAN_LOG_PATH.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = _PACMAN_LOG_RE.match(line.rstrip("\n"))
            if not m:
                continue
            ts_str, tag, msg = m.group("ts"), m.group("tag"), m.group("msg")
            if tag == "PACMAN":
                rm = _PACMAN_RUN_RE.match(msg)
                if rm:
                    last_cmd = rm.group("cmd")
                continue
            am = _ALPM_ACTION_RE.match(msg)
            if not am:
                continue
            action = am.group("action")
            name = am.group("name")
            ver = am.group("ver")
            day = ts_str[:10]
            bucket = daily.setdefault(day, {"date": day, "installed": 0, "upgraded": 0, "removed": 0})
            if action in ("installed", "reinstalled"):
                totals["installed"] += 1
                bucket["installed"] += 1
            elif action in ("upgraded", "downgraded"):
                totals["upgraded"] += 1
                bucket["upgraded"] += 1
            elif action == "removed":
                totals["removed"] += 1
                bucket["removed"] += 1

            via = "yay" if "yay" in last_cmd else ("paru" if "paru" in last_cmd else "pacman")
            events.append(
                {
                    "timestamp": ts_str,
                    "action": action,
                    "source": via,
                    "name": name,
                    "version": ver,
                    "size_bytes": 0,
                    "details": {"command": last_cmd},
                }
            )

    events.reverse()  # newest first
    daily_counts = [daily[k] for k in sorted(daily.keys())[-60:]]
    data = {"events": events, "daily_counts": daily_counts, "totals": totals}
    _LOG_CACHE["mtime"] = st.st_mtime
    _LOG_CACHE["size"] = st.st_size
    _LOG_CACHE["data"] = data
    return {
        "events": events[:limit],
        "daily_counts": daily_counts,
        "totals": totals,
    }


def scan_all(db: Database, sync_snapshots: bool = True) -> dict[str, Any]:
    """Scan all Arch Linux package, toolchain, bin, opt, and desktop sources."""
    custom_sources = db.list_custom_sources()

    pacman_items = scan_pacman_and_aur()
    pacman_desktops = {
        df for item in pacman_items for df in item["details"].get("desktop_files", [])
    }

    flatpak_items = scan_flatpak()
    cargo_items = scan_cargo()
    uv_items = scan_uv()
    pipx_items = scan_pipx()
    npm_items = scan_npm()
    go_items = scan_go()
    bin_items = scan_bin_folders(db, custom_dirs=custom_sources)

    bin_resolved_targets = {
        item["details"].get("resolved_target", "") for item in bin_items if item["details"].get("resolved_target")
    } | {item["details"].get("bin_path", "") for item in bin_items}

    opt_desktop_items = scan_opt_and_desktop(
        pacman_desktops=pacman_desktops,
        bin_resolved_targets=bin_resolved_targets,
        custom_dirs=custom_sources,
    )

    all_items = (
        pacman_items
        + flatpak_items
        + cargo_items
        + uv_items
        + pipx_items
        + npm_items
        + go_items
        + bin_items
        + opt_desktop_items
    )

    # Merge custom icon overrides from the app_icons table
    app_icons = db.list_app_icons()
    for item in all_items:
        override = app_icons.get(item["id"])
        if override and override.get("icon"):
            details = item.setdefault("details", {})
            details["icon"] = override["icon"]
            details["has_custom_icon"] = True
            if override.get("desktop_file"):
                existing_dfs = details.get("desktop_files") or []
                if override["desktop_file"] not in existing_dfs:
                    existing_dfs = [override["desktop_file"]] + existing_dfs
                    details["desktop_files"] = existing_dfs

    if sync_snapshots:
        grouped: dict[str, dict[str, dict[str, Any]]] = {}
        for item in all_items:
            src = item["source"]
            if src in ("pacman", "aur"):
                continue  # tracked directly by /var/log/pacman.log
            grouped.setdefault(src, {})[item["id"]] = {
                "name": item["name"],
                "version": item["version"],
                "size_bytes": item["size_bytes"],
            }
        for src in ("flatpak", "cargo", "uv", "pipx", "npm", "go", "bin", "opt", "desktop"):
            db.sync_source_snapshot(src, grouped.get(src, {}))

    summary = _build_summary(all_items)
    return {
        "items": all_items,
        "summary": summary,
        "tracked_apps": db.list_tracked_apps(),
        "custom_sources": custom_sources,
    }


def _build_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute counts, byte totals, repo breakdowns, top disk users, and health warnings."""
    by_source: dict[str, dict[str, Any]] = {}
    by_repo: dict[str, int] = {}
    pacman_reasons = {"explicit": 0, "dependency": 0, "orphan": 0}
    health_issues: list[dict[str, Any]] = []
    total_bytes = 0

    for item in items:
        src = item["source"]
        sb = int(item.get("size_bytes") or 0)
        total_bytes += sb
        bucket = by_source.setdefault(src, {"source": src, "count": 0, "size_bytes": 0})
        bucket["count"] += 1
        bucket["size_bytes"] += sb

        if src in ("pacman", "aur"):
            repo = item["source_label"]
            by_repo[repo] = by_repo.get(repo, 0) + 1
            r = item["install_reason"]
            if r in pacman_reasons:
                pacman_reasons[r] += 1

        if item["health"] != "ok":
            health_issues.append(
                {
                    "id": item["id"],
                    "name": item["name"],
                    "source": item["source"],
                    "source_label": item["source_label"],
                    "health": item["health"],
                    "reason": item["health_reason"],
                }
            )

    top_largest = sorted(
        [i for i in items if i["size_bytes"] > 0],
        key=lambda x: x["size_bytes"],
        reverse=True,
    )[:15]

    return {
        "total_items": len(items),
        "total_bytes": total_bytes,
        "by_source": sorted(by_source.values(), key=lambda x: x["count"], reverse=True),
        "by_repo": [{"repo": k, "count": v} for k, v in sorted(by_repo.items(), key=lambda kv: kv[1], reverse=True)],
        "pacman_reasons": pacman_reasons,
        "health_issues": health_issues,
        "top_largest": [
            {
                "id": i["id"],
                "name": i["name"],
                "source": i["source"],
                "source_label": i["source_label"],
                "size_bytes": i["size_bytes"],
                "version": i["version"],
            }
            for i in top_largest
        ],
    }


def check_available_updates() -> dict[str, Any]:
    """Check pending updates across pacman, AUR (yay), and Flatpak."""
    updates: list[dict[str, str]] = []
    errors: list[str] = []

    if shutil.which("checkupdates"):
        res = subprocess.run(["checkupdates"], capture_output=True, text=True, check=False, timeout=30)
        if res.returncode in (0, 2):  # checkupdates exits 2 when 0 updates
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    updates.append(
                        {"source": "pacman", "name": parts[0], "old": parts[1], "new": parts[3]}
                    )
        elif res.stderr.strip():
            errors.append(f"checkupdates: {res.stderr.strip()}")

    if shutil.which("yay"):
        res = subprocess.run(["yay", "-Qua"], capture_output=True, text=True, check=False, timeout=30)
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                updates.append({"source": "aur", "name": parts[0], "old": parts[1], "new": parts[3]})

    if shutil.which("flatpak"):
        res = subprocess.run(
            ["flatpak", "remote-ls", "--updates", "--columns=application,version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        for line in res.stdout.splitlines():
            cols = line.split("\t")
            if cols and cols[0].strip():
                updates.append(
                    {
                        "source": "flatpak",
                        "name": cols[0].strip(),
                        "old": "",
                        "new": cols[1].strip() if len(cols) > 1 else "update",
                    }
                )

    return {"updates": updates, "count": len(updates), "errors": errors}
