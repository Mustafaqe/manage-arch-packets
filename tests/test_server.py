"""Tests for ArchVault Flask API endpoints."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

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


def test_api_uninstall_lifecycle_and_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    opt_dir = fake_home / ".local" / "opt"
    apps_dir = fake_home / ".local" / "share" / "applications"
    bin_dir.mkdir(parents=True)

    import archvault.installers as inst
    import archvault.scanners as scn
    import archvault.server as srv

    monkeypatch.setattr(inst, "LOCAL_BIN_DIR", bin_dir)
    monkeypatch.setattr(inst, "LOCAL_OPT_DIR", opt_dir)
    monkeypatch.setattr(inst, "LOCAL_APPS_DIR", apps_dir)
    monkeypatch.setattr(inst, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setenv("HOME", str(fake_home))
    # Keep scan_all fast and isolated from host packages
    monkeypatch.setattr(scn, "scan_pacman_and_aur", lambda: [])
    monkeypatch.setattr(scn, "scan_flatpak", lambda: [])
    monkeypatch.setattr(scn, "scan_npm", lambda: [])
    monkeypatch.setattr(srv, "parse_pacman_history", lambda limit=600: {"events": [], "daily_counts": [], "totals": {"installed": 0, "upgraded": 0, "removed": 0}})

    db = Database(tmp_path / "uninstall_api.db")
    db.update_settings({"default_bin_dir": str(bin_dir), "opt_base_dir": str(opt_dir)})
    app = create_app(db=db)
    client = app.test_client()

    src = tmp_path / "sample-app.sh"
    src.write_text("#!/usr/bin/env bash\necho sample\n", encoding="utf-8")
    os.chmod(src, 0o755)
    inst_res = client.post(
        "/api/bin/install",
        json={
            "source_path": str(src),
            "cmd_name": "sample-app",
            "bin_dir": str(bin_dir),
            "method": "copy",
        },
    )
    assert inst_res.status_code == 200
    bin_path = inst_res.get_json()["bin_path"]

    # Populate inventory cache first
    inv1 = client.get("/api/inventory").get_json()
    item_id = f"bin:{bin_path}"
    assert any(i["id"] == item_id for i in inv1["items"])

    # Preview uninstall
    prev = client.post("/api/uninstall/preview", json={"source": "bin", "id": item_id})
    assert prev.status_code == 200
    assert bin_path in prev.get_json()["paths"]

    # Execute uninstall job
    exec_res = client.post(
        "/api/uninstall/execute",
        json={"source": "bin", "id": item_id, "options": {"trash": True}},
    )
    assert exec_res.status_code == 200
    job_id = exec_res.get_json()["job_id"]

    # Wait for async job completion via /api/jobs/<id>
    snap = {}
    for _ in range(50):
        snap = client.get(f"/api/jobs/{job_id}").get_json()
        if snap["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert snap["status"] == "done"

    # Inventory cache should be invalidated and reflect removal even without ?refresh=1
    inv2 = client.get("/api/inventory").get_json()
    assert not any(i["id"] == item_id for i in inv2["items"])

    hist = client.get("/api/history").get_json()
    assert any(e["action"] == "bin_removed" and e["name"] == "sample-app" for e in hist["events"])
    assert hist["totals"]["bin_removed"] >= 1


def test_api_ui_scale_endpoints_and_callbacks(tmp_path: Path) -> None:
    db = Database(tmp_path / "scale_api.db")
    applied_calls: list[dict[str, object]] = []
    app = create_app(
        db=db,
        scale_info_callback=lambda: {
            "display_scale": 1.25,
            "text_scale": 1.15,
            "main_scale": 1.44,
            "auto_app_scale": 1.15,
            "source": "qt-screen",
            "desktop_runtime": True,
        },
        apply_scale_callback=lambda s: applied_calls.append(dict(s)),
    )
    client = app.test_client()

    scale_res = client.get("/api/system/scale")
    assert scale_res.status_code == 200
    scale_data = scale_res.get_json()
    assert scale_data["mode"] == "auto"
    assert scale_data["effective_scale"] == 1.15
    assert scale_data["main_scale"] == 1.44
    assert scale_data["desktop_runtime"] is True

    upd_res = client.post("/api/settings", json={"ui_scale_mode": "manual", "ui_scale": 1.3})
    assert upd_res.status_code == 200
    assert upd_res.get_json()["ui_scale"] == 1.3
    assert len(applied_calls) == 1
    assert applied_calls[0]["ui_scale_mode"] == "manual"

    after_res = client.get("/api/system/scale").get_json()
    assert after_res["mode"] == "manual"
    assert after_res["effective_scale"] == 1.3


def test_api_bin_icon_lifecycle_and_serving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import archvault.installers as inst
    import archvault.scanners as scn

    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    opt_dir = fake_home / ".local" / "opt"
    apps_dir = fake_home / ".local" / "share" / "applications"
    icons_dir = fake_home / ".local" / "share" / "icons" / "archvault"
    bin_dir.mkdir(parents=True)

    monkeypatch.setattr(inst, "LOCAL_BIN_DIR", bin_dir)
    monkeypatch.setattr(inst, "LOCAL_OPT_DIR", opt_dir)
    monkeypatch.setattr(inst, "LOCAL_APPS_DIR", apps_dir)
    monkeypatch.setattr(inst, "LOCAL_ICONS_DIR", icons_dir)
    monkeypatch.setattr(inst, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(scn, "scan_pacman_and_aur", lambda: [])
    monkeypatch.setattr(scn, "scan_flatpak", lambda: [])
    monkeypatch.setattr(scn, "scan_npm", lambda: [])

    db = Database(tmp_path / "icon_api.db")
    db.update_settings({"default_bin_dir": str(bin_dir), "opt_base_dir": str(opt_dir)})
    app = create_app(db=db)
    client = app.test_client()

    # Upload icon endpoint validates extension and stages file
    bad_up = client.post("/api/bin/upload-icon", data={"file": (io.BytesIO(b"nope"), "bad.txt")})
    assert bad_up.status_code == 400

    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6"/></svg>'
    good_up = client.post("/api/bin/upload-icon", data={"file": (io.BytesIO(svg_bytes), "app.svg")})
    assert good_up.status_code == 200
    staged_icon = good_up.get_json()["path"]

    # Install binary with icon
    src = tmp_path / "myapp.sh"
    src.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    os.chmod(src, 0o755)
    inst_res = client.post(
        "/api/bin/install",
        json={
            "source_path": str(src),
            "cmd_name": "myapp",
            "bin_dir": str(bin_dir),
            "method": "copy",
            "create_desktop": True,
            "icon": staged_icon,
        },
    )
    assert inst_res.status_code == 200
    inst_data = inst_res.get_json()
    managed_icon = inst_data["icon"]
    assert Path(managed_icon).is_file()
    assert Path(managed_icon).parent == icons_dir

    # Serve icon via /api/icon with safe headers
    icon_resp = client.get(f"/api/icon?spec={managed_icon}")
    assert icon_resp.status_code == 200
    assert icon_resp.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'none'" in icon_resp.headers.get("Content-Security-Policy", "")

    # Theme suggestions and non-image rejection
    sugg = client.get("/api/icon/suggestions")
    assert sugg.status_code == 200
    assert "archvault" in sugg.get_json()["icons"]
    assert client.get(f"/api/icon?spec={src}").status_code == 404

    # Inventory reports custom icon
    inv = client.get("/api/inventory").get_json()
    bin_item = next(i for i in inv["items"] if i["id"] == f"bin:{inst_data['bin_path']}")
    assert bin_item["details"]["has_custom_icon"] is True
    assert bin_item["details"]["icon"] == managed_icon

    # Inspect icon context and update to theme icon name
    ctx = client.post("/api/bin/icon-inspect", json={"bin_path": inst_data["bin_path"]})
    assert ctx.status_code == 200
    assert ctx.get_json()["current_icon"] == managed_icon

    upd = client.post(
        "/api/bin/icon",
        json={
            "bin_path": inst_data["bin_path"],
            "icon": "utilities-terminal",
            "create_desktop": True,
            "app_name": "My App",
            "terminal_app": True,
        },
    )
    assert upd.status_code == 200
    assert upd.get_json()["icon"] == "utilities-terminal"
    assert not Path(managed_icon).exists()
    desktop_text = Path(inst_data["desktop_file"]).read_text(encoding="utf-8")
    assert "Icon=utilities-terminal" in desktop_text
    assert "Name=My App" in desktop_text
    assert "Terminal=true" in desktop_text

    # Clear icon
    clr = client.post(
        "/api/bin/icon",
        json={"bin_path": inst_data["bin_path"], "icon": "", "create_desktop": True},
    )
    assert clr.status_code == 200
    assert clr.get_json()["icon"] == ""
    assert "Icon=application-x-executable" in Path(inst_data["desktop_file"]).read_text(encoding="utf-8")
