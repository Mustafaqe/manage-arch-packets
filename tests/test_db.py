"""Tests for ArchVault SQLite database and snapshot diff tracking."""

from __future__ import annotations

from pathlib import Path

from archvault.db import Database


def test_tracked_app_lifecycle(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    app_id = db.add_tracked_app(
        {
            "name": "mytool",
            "bin_name": "mytool",
            "source_type": "curl",
            "install_method": "copy",
            "source_url": "https://example.com/mytool",
            "sha256": "abc123",
            "bin_path": str(tmp_path / "bin" / "mytool"),
            "size_bytes": 4096,
        }
    )
    items = db.list_tracked_apps()
    assert len(items) == 1
    assert items[0]["id"] == app_id
    assert items[0]["status"] == "installed"

    db.mark_tracked_uninstalled(app_id)
    assert db.list_tracked_apps(include_removed=False) == []
    all_items = db.list_tracked_apps(include_removed=True)
    assert len(all_items) == 1
    assert all_items[0]["status"] == "uninstalled"


def test_tracked_app_lookup_by_opt_and_desktop(tmp_path: Path) -> None:
    db = Database(tmp_path / "lookup.db")
    bin_p = str(tmp_path / "bin" / "tool")
    opt_p = str(tmp_path / "opt" / "tool-1.0")
    desk_p = str(tmp_path / "apps" / "tool.desktop")
    app_id = db.add_tracked_app(
        {
            "name": "tool",
            "bin_name": "tool",
            "source_type": "curl",
            "install_method": "opt_symlink",
            "bin_path": bin_p,
            "opt_dir": opt_p,
            "desktop_file": desk_p,
        }
    )
    assert db.get_tracked_by_bin_path(bin_p)["id"] == app_id
    assert db.get_tracked_by_opt_dir(opt_p)["id"] == app_id
    assert db.get_tracked_by_desktop_file(desk_p)["id"] == app_id
    db.mark_tracked_uninstalled(app_id)
    assert db.get_tracked_by_opt_dir(opt_p) is None
    assert db.get_tracked_by_desktop_file(desk_p) is None


def test_tracked_app_icon_column_and_migration(tmp_path: Path) -> None:
    import sqlite3

    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE tracked_apps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            bin_name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            install_method TEXT NOT NULL,
            source_url TEXT DEFAULT '',
            sha256 TEXT DEFAULT '',
            version TEXT DEFAULT '',
            bin_path TEXT NOT NULL,
            target_path TEXT DEFAULT '',
            opt_dir TEXT DEFAULT '',
            desktop_file TEXT DEFAULT '',
            size_bytes INTEGER DEFAULT 0,
            metadata_json TEXT DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'installed',
            installed_at TEXT NOT NULL,
            uninstalled_at TEXT DEFAULT ''
        );
        """
    )
    conn.commit()
    conn.close()

    db = Database(legacy_db)
    app_id = db.add_tracked_app(
        {
            "name": "tool",
            "bin_name": "tool",
            "source_type": "local",
            "install_method": "copy",
            "bin_path": str(tmp_path / "bin" / "tool"),
            "icon": "utilities-terminal",
        }
    )
    loaded = db.get_tracked_by_id(app_id)
    assert loaded is not None
    assert loaded["icon"] == "utilities-terminal"

    db.update_tracked_app(app_id, {"icon": "/tmp/custom.svg"})
    assert db.get_tracked_by_id(app_id)["icon"] == "/tmp/custom.svg"


def test_snapshot_diff_records_events(tmp_path: Path) -> None:
    db = Database(tmp_path / "snap.db")
    # Initial snapshot establishes baseline without noisy events
    first = db.sync_source_snapshot(
        "cargo",
        {"cargo:bacon": {"name": "bacon", "version": "3.23.0", "size_bytes": 1000}},
    )
    assert first == {"added": 0, "removed": 0}
    assert db.list_events() == []

    # Second scan adds ripgrep and removes bacon
    second = db.sync_source_snapshot(
        "cargo",
        {"cargo:rg": {"name": "rg", "version": "14.0.0", "size_bytes": 2000}},
    )
    assert second == {"added": 1, "removed": 1}
    events = db.list_events()
    actions = {(e["action"], e["name"]) for e in events}
    assert ("detected_install", "rg") in actions
    assert ("detected_remove", "bacon") in actions


def test_settings_and_custom_sources(tmp_path: Path) -> None:
    db = Database(tmp_path / "cfg.db")
    defaults = db.get_settings()
    assert defaults["trash_on_remove"] is True
    assert defaults["ui_scale_mode"] == "auto"
    assert defaults["ui_scale"] == 1.0

    updated = db.update_settings(
        {
            "trash_on_remove": False,
            "default_bin_dir": "/usr/local/bin",
            "ui_scale_mode": "manual",
            "ui_scale": 1.35,
        }
    )
    assert updated["trash_on_remove"] is False
    assert updated["default_bin_dir"] == "/usr/local/bin"
    assert updated["ui_scale_mode"] == "manual"
    assert updated["ui_scale"] == 1.35

    clamped = db.update_settings({"ui_scale": 9.9, "ui_scale_mode": "invalid"})
    assert clamped["ui_scale"] == 2.0
    assert clamped["ui_scale_mode"] == "auto"

    watch_dir = tmp_path / "apps"
    watch_dir.mkdir()
    cs = db.add_custom_source("My Apps", str(watch_dir), "bin_dir")
    assert cs["label"] == "My Apps"
    assert len(db.list_custom_sources()) == 1
    db.remove_custom_source(cs["id"])
    assert db.list_custom_sources() == []
