"""Tests for ArchVault Flask API endpoints."""

from __future__ import annotations

import os
from pathlib import Path

from archvault.db import Database
from archvault.server import create_app


def test_flask_api_endpoints(tmp_path: Path) -> None:
    db = Database(tmp_path / "api.db")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    db.update_settings({"default_bin_dir": str(bin_dir)})

    app = create_app(db=db)
    client = app.test_client()

    assert client.get("/").status_code == 200
    assert client.get("/api/health").get_json()["ok"] is True

    inv = client.get("/api/inventory").get_json()
    assert inv["summary"]["total_items"] > 0

    hist = client.get("/api/history?limit=20").get_json()
    assert "events" in hist and "daily_counts" in hist

    # Inspect + install local script into temp bin dir via API
    local_script = tmp_path / "demo-cli.sh"
    local_script.write_text("#!/usr/bin/env bash\necho demo\n", encoding="utf-8")
    os.chmod(local_script, 0o755)

    ins_local = client.post("/api/bin/inspect-local", json={"path": str(local_script)})
    assert ins_local.status_code == 200
    assert ins_local.get_json()["suggested_cmd"] == "demo-cli"

    inst = client.post(
        "/api/bin/install",
        json={
            "source_path": str(local_script),
            "cmd_name": "demo-cli",
            "bin_dir": str(bin_dir),
            "method": "copy",
        },
    )
    assert inst.status_code == 200
    assert (bin_dir / "demo-cli").is_file()

    exp = client.get("/api/export")
    assert exp.status_code == 200
    assert "pacman_explicit" in exp.get_json()
