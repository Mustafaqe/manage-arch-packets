"""Tests for ArchVault multi-source scanners."""

from __future__ import annotations

import os
from pathlib import Path

from archvault.db import Database
from archvault.scanners import detect_file_kind, parse_human_size, parse_pacman_history, scan_all, scan_bin_folders


def test_parse_human_size() -> None:
    assert parse_human_size("441.9\xa0MB") == 441_900_000
    assert parse_human_size("10.15 MiB") == int(10.15 * 1024 * 1024)
    assert parse_human_size("3.3 GB") == int(3.3 * 1000**3)
    assert parse_human_size("invalid") == 0


def test_detect_file_kind(tmp_path: Path) -> None:
    sh = tmp_path / "run.sh"
    sh.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    assert detect_file_kind(sh) == "shell-script"

    py = tmp_path / "tool.py"
    py.write_text("#!/usr/bin/env python3\nprint(1)\n", encoding="utf-8")
    assert detect_file_kind(py) == "python-script"

    elf = tmp_path / "myelf"
    elf.write_bytes(b"\x7fELF" + b"\x00" * 32)
    assert detect_file_kind(elf) == "elf"

    appimg = tmp_path / "Cool.AppImage"
    appimg.write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x02" + b"\x00" * 20)
    assert detect_file_kind(appimg) == "appimage"

    broken = tmp_path / "dangling"
    os.symlink(tmp_path / "does-not-exist", broken)
    assert detect_file_kind(broken) == "broken-symlink"


def test_live_pacman_and_system_scan(tmp_path: Path) -> None:
    db = Database(tmp_path / "scan.db")
    data = scan_all(db, sync_snapshots=True)
    assert data["summary"]["total_items"] > 100
    sources = {s["source"] for s in data["summary"]["by_source"]}
    assert "pacman" in sources
    assert "bin" in sources

    hist = parse_pacman_history(limit=50)
    assert len(hist["events"]) > 0
    assert hist["totals"]["installed"] > 0


def test_scan_bin_folders_reports_icons_and_dedupes_desktops(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    apps_dir = fake_home / ".local" / "share" / "applications"
    bin_dir.mkdir(parents=True)
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    app_a = bin_dir / "alpha"
    app_a.write_text("#!/bin/sh\necho a\n", encoding="utf-8")
    os.chmod(app_a, 0o755)

    app_b = bin_dir / "beta"
    app_b.write_text("#!/bin/sh\necho b\n", encoding="utf-8")
    os.chmod(app_b, 0o755)

    icon_file = tmp_path / "alpha.svg"
    icon_file.write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

    (apps_dir / "alpha.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Alpha\nExec={app_a}\nIcon={icon_file}\n",
        encoding="utf-8",
    )
    (apps_dir / "beta.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Beta\nExec={app_b}\nIcon=application-x-executable\n",
        encoding="utf-8",
    )

    db = Database(tmp_path / "bin_icons.db")
    db.add_tracked_app(
        {
            "name": "Alpha",
            "bin_name": "alpha",
            "source_type": "local",
            "install_method": "copy",
            "bin_path": str(app_a),
            "icon": str(icon_file),
            "desktop_file": str(apps_dir / "alpha.desktop"),
        }
    )

    items = {i["name"]: i for i in scan_bin_folders(db)}
    assert items["alpha"]["details"]["desktop_files"] == [str(apps_dir / "alpha.desktop")]
    assert items["alpha"]["details"]["icon"] == str(icon_file)
    assert items["alpha"]["details"]["has_custom_icon"] is True

    assert items["beta"]["details"]["icon"] == "application-x-executable"
    assert items["beta"]["details"]["has_custom_icon"] is False
