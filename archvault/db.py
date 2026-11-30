"""SQLite persistence for ArchVault tracked apps, snapshots, custom sources, and events."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .scale import (
    DEFAULT_UI_SCALE,
    DEFAULT_UI_SCALE_MODE,
    normalize_ui_scale,
    normalize_ui_scale_mode,
)

DEFAULT_DATA_DIR = Path.home() / ".local" / "share" / "archvault"
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "archvault.db"

DEFAULT_SETTINGS: dict[str, Any] = {
    "default_bin_dir": str(Path.home() / ".local" / "bin"),
    "trash_on_remove": True,
    "auto_desktop_for_gui": True,
    "opt_base_dir": str(Path.home() / ".local" / "opt"),
    "ui_scale_mode": DEFAULT_UI_SCALE_MODE,
    "ui_scale": DEFAULT_UI_SCALE,
}


def utc_now_iso() -> str:
    """Return current local-aware ISO-8601 timestamp string."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Database:
    """Thread-safe SQLite repository for ArchVault state."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tracked_apps (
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
                    icon TEXT DEFAULT '',
                    size_bytes INTEGER DEFAULT 0,
                    metadata_json TEXT DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'installed',
                    installed_at TEXT NOT NULL,
                    uninstalled_at TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_tracked_bin_path
                    ON tracked_apps(bin_path);
                CREATE INDEX IF NOT EXISTS idx_tracked_status
                    ON tracked_apps(status);
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracked_apps)").fetchall()}
            if "icon" not in cols:
                conn.execute("ALTER TABLE tracked_apps ADD COLUMN icon TEXT DEFAULT ''")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    action TEXT NOT NULL,
                    source TEXT NOT NULL,
                    name TEXT NOT NULL,
                    version TEXT DEFAULT '',
                    size_bytes INTEGER DEFAULT 0,
                    details_json TEXT DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_events_timestamp
                    ON events(timestamp DESC);

                CREATE TABLE IF NOT EXISTS snapshots (
                    source TEXT PRIMARY KEY,
                    items_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS custom_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL DEFAULT 'bin_dir',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_icons (
                    app_id TEXT PRIMARY KEY,
                    icon TEXT NOT NULL DEFAULT '',
                    desktop_file TEXT NOT NULL DEFAULT '',
                    app_name TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )
            for key, val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value_json) VALUES (?, ?)",
                    (key, json.dumps(val)),
                )

    def get_settings(self) -> dict[str, Any]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        merged = dict(DEFAULT_SETTINGS)
        for row in rows:
            try:
                merged[row["key"]] = json.loads(row["value_json"])
            except json.JSONDecodeError:
                pass
        merged["ui_scale_mode"] = normalize_ui_scale_mode(merged.get("ui_scale_mode"))
        merged["ui_scale"] = normalize_ui_scale(merged.get("ui_scale"))
        return merged

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as conn:
            for key, val in updates.items():
                if key in DEFAULT_SETTINGS:
                    clean_val = val
                    if key == "ui_scale_mode":
                        clean_val = normalize_ui_scale_mode(val)
                    elif key == "ui_scale":
                        clean_val = normalize_ui_scale(val)
                    conn.execute(
                        "INSERT INTO settings(key, value_json) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                        (key, json.dumps(clean_val)),
                    )
        return self.get_settings()

    def add_tracked_app(self, data: dict[str, Any]) -> int:
        now = data.get("installed_at") or utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tracked_apps (
                    name, bin_name, source_type, install_method, source_url, sha256,
                    version, bin_path, target_path, opt_dir, desktop_file, icon, size_bytes,
                    metadata_json, status, installed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'installed', ?)
                """,
                (
                    data["name"],
                    data["bin_name"],
                    data.get("source_type", "local"),
                    data.get("install_method", "copy"),
                    data.get("source_url", ""),
                    data.get("sha256", ""),
                    data.get("version", ""),
                    data["bin_path"],
                    data.get("target_path", ""),
                    data.get("opt_dir", ""),
                    data.get("desktop_file", ""),
                    data.get("icon", ""),
                    int(data.get("size_bytes", 0) or 0),
                    json.dumps(data.get("metadata", {})),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_tracked_apps(self, include_removed: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM tracked_apps"
        if not include_removed:
            query += " WHERE status = 'installed'"
        query += " ORDER BY id DESC"
        with self.connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_tracked(r) for r in rows]

    def get_tracked_by_id(self, app_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tracked_apps WHERE id = ?", (app_id,)).fetchone()
        return self._row_to_tracked(row) if row else None

    def _get_tracked_by_column(self, column: str, value: str) -> dict[str, Any] | None:
        if column not in {"bin_path", "opt_dir", "desktop_file"}:
            raise ValueError(f"Unsupported tracked lookup column: {column}")
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT * FROM tracked_apps WHERE {column} = ? AND status = 'installed' ORDER BY id DESC LIMIT 1",
                (value,),
            ).fetchone()
        return self._row_to_tracked(row) if row else None

    def get_tracked_by_bin_path(self, bin_path: str) -> dict[str, Any] | None:
        return self._get_tracked_by_column("bin_path", bin_path)

    def get_tracked_by_opt_dir(self, opt_dir: str) -> dict[str, Any] | None:
        return self._get_tracked_by_column("opt_dir", opt_dir)

    def get_tracked_by_desktop_file(self, desktop_file: str) -> dict[str, Any] | None:
        return self._get_tracked_by_column("desktop_file", desktop_file)

    def update_tracked_app(self, app_id: int, updates: dict[str, Any]) -> None:
        allowed = {
            "name",
            "bin_name",
            "bin_path",
            "target_path",
            "opt_dir",
            "desktop_file",
            "icon",
            "version",
            "size_bytes",
            "status",
            "uninstalled_at",
            "metadata_json",
        }
        fields: list[str] = []
        values: list[Any] = []
        for k, v in updates.items():
            if k == "metadata":
                fields.append("metadata_json = ?")
                values.append(json.dumps(v))
            elif k in allowed:
                fields.append(f"{k} = ?")
                values.append(v)
        if not fields:
            return
        values.append(app_id)
        with self.connect() as conn:
            conn.execute(f"UPDATE tracked_apps SET {', '.join(fields)} WHERE id = ?", values)

    def mark_tracked_uninstalled(self, app_id: int) -> None:
        self.update_tracked_app(
            app_id,
            {"status": "uninstalled", "uninstalled_at": utc_now_iso()},
        )

    @staticmethod
    def _row_to_tracked(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
        except json.JSONDecodeError:
            item["metadata"] = {}
        return item

    def log_event(
        self,
        action: str,
        source: str,
        name: str,
        version: str = "",
        size_bytes: int = 0,
        details: dict[str, Any] | None = None,
        timestamp: str | None = None,
    ) -> int:
        ts = timestamp or utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (timestamp, action, source, name, version, size_bytes, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, action, source, name, version, int(size_bytes or 0), json.dumps(details or {})),
            )
            return int(cur.lastrowid)

    def list_events(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY timestamp DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["details"] = json.loads(item.pop("details_json") or "{}")
            except json.JSONDecodeError:
                item["details"] = {}
            result.append(item)
        return result

    def sync_source_snapshot(self, source: str, current_items: dict[str, dict[str, Any]]) -> dict[str, int]:
        """Compare current source inventory with stored snapshot and record external diffs."""
        now = utc_now_iso()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT items_json FROM snapshots WHERE source = ?",
                (source,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO snapshots(source, items_json, updated_at) VALUES (?, ?, ?)",
                    (source, json.dumps(current_items), now),
                )
                return {"added": 0, "removed": 0}

            try:
                prev_items: dict[str, dict[str, Any]] = json.loads(row["items_json"])
            except json.JSONDecodeError:
                prev_items = {}

            added_keys = set(current_items) - set(prev_items)
            removed_keys = set(prev_items) - set(current_items)

            for key in sorted(added_keys):
                info = current_items[key]
                conn.execute(
                    """
                    INSERT INTO events (timestamp, action, source, name, version, size_bytes, details_json)
                    VALUES (?, 'detected_install', ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        source,
                        info.get("name", key),
                        info.get("version", ""),
                        int(info.get("size_bytes", 0) or 0),
                        json.dumps({"key": key, "origin": "external_snapshot_diff"}),
                    ),
                )

            for key in sorted(removed_keys):
                info = prev_items[key]
                conn.execute(
                    """
                    INSERT INTO events (timestamp, action, source, name, version, size_bytes, details_json)
                    VALUES (?, 'detected_remove', ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        source,
                        info.get("name", key),
                        info.get("version", ""),
                        int(info.get("size_bytes", 0) or 0),
                        json.dumps({"key": key, "origin": "external_snapshot_diff"}),
                    ),
                )

            if added_keys or removed_keys:
                conn.execute(
                    "UPDATE snapshots SET items_json = ?, updated_at = ? WHERE source = ?",
                    (json.dumps(current_items), now, source),
                )
            return {"added": len(added_keys), "removed": len(removed_keys)}

    def list_custom_sources(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM custom_sources ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    def add_custom_source(self, label: str, path: str, kind: str = "bin_dir") -> dict[str, Any]:
        resolved = str(Path(path).expanduser().resolve())
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO custom_sources(label, path, kind, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET label = excluded.label, kind = excluded.kind
                """,
                (label.strip() or Path(resolved).name, resolved, kind, now),
            )
            row = conn.execute("SELECT * FROM custom_sources WHERE path = ?", (resolved,)).fetchone()
        return dict(row)

    def remove_custom_source(self, source_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM custom_sources WHERE id = ?", (source_id,))

    # ── App icon overrides ──────────────────────────────────────────────

    def get_app_icon(self, app_id: str) -> dict[str, Any] | None:
        """Return the custom icon override for an inventory app_id, or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM app_icons WHERE app_id = ?", (app_id,)
            ).fetchone()
        return dict(row) if row else None

    def set_app_icon(
        self,
        app_id: str,
        icon: str,
        desktop_file: str = "",
        app_name: str = "",
        source: str = "",
    ) -> dict[str, Any]:
        """Upsert a custom icon override for any inventory item."""
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO app_icons (app_id, icon, desktop_file, app_name, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(app_id) DO UPDATE SET
                    icon = excluded.icon,
                    desktop_file = excluded.desktop_file,
                    app_name = CASE WHEN excluded.app_name != '' THEN excluded.app_name ELSE app_icons.app_name END,
                    source = CASE WHEN excluded.source != '' THEN excluded.source ELSE app_icons.source END,
                    updated_at = excluded.updated_at
                """,
                (app_id, icon, desktop_file, app_name, source, now),
            )
            row = conn.execute(
                "SELECT * FROM app_icons WHERE app_id = ?", (app_id,)
            ).fetchone()
        return dict(row)

    def remove_app_icon(self, app_id: str) -> None:
        """Delete the custom icon override for an inventory item."""
        with self.connect() as conn:
            conn.execute("DELETE FROM app_icons WHERE app_id = ?", (app_id,))

    def list_app_icons(self) -> dict[str, dict[str, Any]]:
        """Return all custom icon overrides keyed by app_id."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM app_icons").fetchall()
        return {row["app_id"]: dict(row) for row in rows}
