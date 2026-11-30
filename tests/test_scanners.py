"""Tests for ArchVault multi-source scanners."""

from __future__ import annotations

import os
from pathlib import Path

from archvault.db import Database
from archvault.scanners import detect_file_kind, parse_human_size, parse_pacman_history, scan_all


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
