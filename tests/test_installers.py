"""Tests for ArchVault curl parser, archive extraction, bin installer, and trash uninstaller."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

import pytest

from archvault.db import Database
from archvault.installers import (
    discover_icons_in_path,
    execute_uninstall_job,
    inspect_bin_icon_context,
    inspect_curl_input,
    install_to_bin,
    Job,
    manage_bin_action,
    preview_uninstall,
    sanitize_cmd_name,
    set_bin_icon,
    validate_cmd_name,
)


def test_cmd_name_helpers() -> None:
    assert sanitize_cmd_name("EpicGamesLauncher-x86_64.AppImage") == "EpicGamesLauncher"
    assert sanitize_cmd_name("gh_2.83.1_linux_amd64.tar.gz") == "gh"
    assert sanitize_cmd_name("my-script.sh") == "my-script"
    assert validate_cmd_name("my_tool-1.0") == "my_tool-1.0"
    with pytest.raises(ValueError):
        validate_cmd_name("../bad")


def test_inspect_curl_pipe_command() -> None:
    res = inspect_curl_input("curl -fsSL https://example.com/install.sh | bash")
    assert res["mode"] == "script"
    assert res["url"] == "https://example.com/install.sh"
    assert res["shell"] == "bash"


def test_install_local_binary_and_archive_to_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    opt_dir = fake_home / ".local" / "opt"
    apps_dir = fake_home / ".local" / "share" / "applications"
    bin_dir.mkdir(parents=True)

    import archvault.installers as inst
    monkeypatch.setattr(inst, "LOCAL_BIN_DIR", bin_dir)
    monkeypatch.setattr(inst, "LOCAL_OPT_DIR", opt_dir)
    monkeypatch.setattr(inst, "LOCAL_APPS_DIR", apps_dir)
    monkeypatch.setattr(inst, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setenv("HOME", str(fake_home))

    db = Database(tmp_path / "inst.db")
    db.update_settings({"default_bin_dir": str(bin_dir), "opt_base_dir": str(opt_dir)})

    # 1. Install single python script without shebang -> wrapper created
    src_py = tmp_path / "hello.py"
    src_py.write_text("print('hello-from-bin')\n", encoding="utf-8")
    res1 = install_to_bin(
        db=db,
        source_path=str(src_py),
        cmd_name="hello-py",
        bin_dir=str(bin_dir),
        method="wrapper",
        create_desktop=True,
    )
    installed_bin = Path(res1["bin_path"])
    assert installed_bin.is_file()
    assert os.access(installed_bin, os.X_OK)
    assert Path(res1["desktop_file"]).is_file()

    # 2. Rename bin entry
    ren = manage_bin_action(db, str(installed_bin), "rename", new_name="hello-renamed")
    assert Path(ren["new_path"]).is_file()
    assert not installed_bin.exists()

    # 3. Install a tar.gz bundle into opt + symlink
    bundle_src = tmp_path / "bundle_src" / "mytool-1.0" / "bin"
    bundle_src.mkdir(parents=True)
    exe = bundle_src / "mytool"
    exe.write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    os.chmod(exe, 0o755)
    tar_path = tmp_path / "mytool-1.0-linux-amd64.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(tmp_path / "bundle_src" / "mytool-1.0", arcname="mytool-1.0")

    res2 = install_to_bin(
        db=db,
        source_path=str(tar_path),
        cmd_name="mytool",
        bin_dir=str(bin_dir),
        source_type="curl",
        source_url="https://example.com/mytool.tar.gz",
    )
    bin_link = Path(res2["bin_path"])
    assert bin_link.is_symlink()
    assert Path(res2["opt_dir"]).is_dir()

    # 4. Uninstall cleanly (moves to Trash under fake HOME)
    job = Job(id="j1", kind="uninstall", title="test")
    execute_uninstall_job(job, db, source="bin", item_id=f"bin:{bin_link}", options={"trash": True})
    assert not bin_link.exists() and not bin_link.is_symlink()
    assert not Path(res2["opt_dir"]).exists()
    assert db.get_tracked_by_bin_path(str(bin_link)) is None


def test_uninstall_opt_and_desktop_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    opt_dir = fake_home / ".local" / "opt"
    apps_dir = fake_home / ".local" / "share" / "applications"
    bin_dir.mkdir(parents=True)

    import archvault.installers as inst

    monkeypatch.setattr(inst, "LOCAL_BIN_DIR", bin_dir)
    monkeypatch.setattr(inst, "LOCAL_OPT_DIR", opt_dir)
    monkeypatch.setattr(inst, "LOCAL_APPS_DIR", apps_dir)
    monkeypatch.setattr(inst, "STAGING_DIR", tmp_path / "staging")
    monkeypatch.setenv("HOME", str(fake_home))

    db = Database(tmp_path / "opt_desk.db")
    db.update_settings({"default_bin_dir": str(bin_dir), "opt_base_dir": str(opt_dir)})

    # Create and install a bundle via opt_symlink + desktop file
    bundle_dir = tmp_path / "pkg" / "widget-1.0"
    bundle_dir.mkdir(parents=True)
    exe = bundle_dir / "widget"
    exe.write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    os.chmod(exe, 0o755)
    tar_path = tmp_path / "widget-1.0.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(bundle_dir, arcname="widget-1.0")

    res = install_to_bin(
        db=db,
        source_path=str(tar_path),
        cmd_name="widget",
        bin_dir=str(bin_dir),
        create_desktop=True,
    )
    bin_link = Path(res["bin_path"])
    installed_opt = Path(res["opt_dir"])
    desk_file = Path(res["desktop_file"])
    assert bin_link.is_symlink() and installed_opt.is_dir() and desk_file.is_file()

    # 1. Removing the .desktop entry should keep the binary & opt dir and clear tracked desktop_file
    desk_preview = preview_uninstall(db, "desktop", f"desktop:{desk_file.name}")
    assert desk_preview["paths"] == [str(desk_file)]
    execute_uninstall_job(Job(id="jd", kind="uninstall", title="desk"), db, "desktop", f"desktop:{desk_file.name}", {"trash": False})
    assert not desk_file.exists()
    assert bin_link.is_symlink() and installed_opt.is_dir()
    assert db.get_tracked_by_bin_path(str(bin_link))["desktop_file"] == ""

    # 2. Removing the opt directory should clean linked bin symlink & mark tracked uninstalled
    opt_preview = preview_uninstall(db, "opt", f"opt:{installed_opt}")
    assert str(installed_opt) in opt_preview["paths"]
    assert str(bin_link) in opt_preview["paths"]
    execute_uninstall_job(Job(id="jo", kind="uninstall", title="opt"), db, "opt", f"opt:{installed_opt}", {"trash": True})
    assert not installed_opt.exists()
    assert not bin_link.exists() and not bin_link.is_symlink()
    assert db.get_tracked_by_opt_dir(str(installed_opt)) is None


def test_uninstall_uv_pipx_cargo_bin_go_and_pacman_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)

    import archvault.installers as inst

    monkeypatch.setattr(inst, "LOCAL_BIN_DIR", bin_dir)
    monkeypatch.setattr(inst, "LOCAL_OPT_DIR", fake_home / ".local" / "opt")
    monkeypatch.setattr(inst, "LOCAL_APPS_DIR", fake_home / ".local" / "share" / "applications")
    monkeypatch.setenv("HOME", str(fake_home))

    db = Database(tmp_path / "toolchains.db")

    # uv fallback when uv CLI is missing
    uv_tool = fake_home / ".local" / "share" / "uv" / "tools" / "demo-uv"
    (uv_tool / "bin").mkdir(parents=True)
    uv_exe = uv_tool / "bin" / "demo-uv"
    uv_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_link = bin_dir / "demo-uv"
    uv_link.symlink_to(uv_exe)
    monkeypatch.setattr(inst, "_resolve_tool_bin", lambda tool, *fb: None)
    uv_prev = preview_uninstall(db, "uv", "uv:demo-uv")
    assert uv_prev["supports_trash"] is True
    assert str(uv_tool) in uv_prev["paths"]
    assert str(uv_link) in uv_prev["paths"]
    execute_uninstall_job(Job(id="juv", kind="uninstall", title="uv"), db, "uv", "uv:demo-uv", {"trash": False})
    assert not uv_tool.exists() and not uv_link.is_symlink()

    # pipx fallback when pipx CLI is missing
    pipx_venv = fake_home / ".local" / "share" / "pipx" / "venvs" / "demo-pipx"
    (pipx_venv / "bin").mkdir(parents=True)
    pipx_exe = pipx_venv / "bin" / "demo-pipx"
    pipx_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    pipx_link = bin_dir / "demo-pipx"
    pipx_link.symlink_to(pipx_exe)
    execute_uninstall_job(Job(id="jpx", kind="uninstall", title="pipx"), db, "pipx", "pipx:demo-pipx", {"trash": False})
    assert not pipx_venv.exists() and not pipx_link.is_symlink()

    # cargo-bin preview and uninstall
    cargo_bin_file = fake_home / ".cargo" / "bin" / "my-cargo-bin"
    cargo_bin_file.parent.mkdir(parents=True)
    cargo_bin_file.write_text("elf", encoding="utf-8")
    cargo_link = bin_dir / "my-cargo-bin"
    cargo_link.symlink_to(cargo_bin_file)
    c_prev = preview_uninstall(db, "cargo", "cargo-bin:my-cargo-bin")
    assert c_prev["supports_trash"] is True
    assert str(cargo_bin_file) in c_prev["paths"]
    execute_uninstall_job(Job(id="jcb", kind="uninstall", title="cargo-bin"), db, "cargo", "cargo-bin:my-cargo-bin", {"trash": True})
    assert not cargo_bin_file.exists() and not cargo_link.is_symlink()

    # go uninstall cleans ~/go/bin and symlink
    go_bin_file = fake_home / "go" / "bin" / "my-go-tool"
    go_bin_file.parent.mkdir(parents=True)
    go_bin_file.write_text("elf", encoding="utf-8")
    go_link = bin_dir / "my-go-tool"
    go_link.symlink_to(go_bin_file)
    execute_uninstall_job(Job(id="jgo", kind="uninstall", title="go"), db, "go", "go:my-go-tool", {"trash": True})
    assert not go_bin_file.exists() and not go_link.is_symlink()

    # pacman blocked preview vs cascade preview (mocked subprocess)
    class FakeProc:
        def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        if "-Rcsp" in cmd:
            return FakeProc(0, stdout="dep|1.0-1|1024\npkg|1.0-1|2048\n")
        return FakeProc(1, stderr="error: failed to prepare transaction (could not satisfy dependencies)\n:: removing pkg breaks dependency 'pkg' required by dep\n")

    monkeypatch.setattr(inst.subprocess, "run", fake_run)
    p1 = preview_uninstall(db, "pacman", "pacman:pkg")
    assert p1["blocked"] is True and p1["supports_cascade"] is True
    p2 = preview_uninstall(db, "pacman", "pacman:pkg", extra={"cascade": True})
    assert p2["blocked"] is False and p2["total_freed_bytes"] == 3072
    assert "-Rcns" in p2["command_preview"]


def test_bin_icon_install_update_discovery_and_uninstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    import subprocess
    import archvault.installers as inst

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

    db = Database(tmp_path / "icons.db")
    db.update_settings({"default_bin_dir": str(bin_dir), "opt_base_dir": str(opt_dir)})

    # 1. Discover icons inside a folder
    app_bundle = tmp_path / "app_bundle"
    (app_bundle / "icons").mkdir(parents=True)
    (app_bundle / "favicon.png").write_bytes(b"\x89PNG" + b"\x00" * 100)
    best_svg = app_bundle / "icons" / "mygui.svg"
    best_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"/>', encoding="utf-8")
    discovered = discover_icons_in_path(app_bundle, preferred_name="mygui")
    assert discovered[0]["abs_path"] == str(best_svg)

    # 2. Install binary with custom SVG icon + .desktop entry
    src_bin = tmp_path / "mygui"
    src_bin.write_text("#!/usr/bin/env bash\necho gui\n", encoding="utf-8")
    os.chmod(src_bin, 0o755)
    res = install_to_bin(
        db=db,
        source_path=str(src_bin),
        cmd_name="mygui",
        bin_dir=str(bin_dir),
        method="copy",
        create_desktop=True,
        icon=str(best_svg),
    )
    managed_svg = Path(res["icon"])
    desk_path = Path(res["desktop_file"])
    assert managed_svg.is_file() and managed_svg.parent == icons_dir
    assert f"Icon={managed_svg}" in desk_path.read_text(encoding="utf-8")
    if shutil.which("desktop-file-validate"):
        val = subprocess.run(["desktop-file-validate", str(desk_path)], capture_output=True, text=True, check=False)
        assert val.returncode == 0, val.stderr

    # 3. Updating existing .desktop with a new PNG icon preserves extra keys and cleans old managed SVG
    new_png = tmp_path / "logo.png"
    new_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 80)
    desk_path.write_text(
        desk_path.read_text(encoding="utf-8") + "MimeType=text/plain;\n[Desktop Action New]\nName=New\nExec=mygui\n",
        encoding="utf-8",
    )
    upd = set_bin_icon(db, res["bin_path"], icon=str(new_png))
    managed_png = Path(upd["icon"])
    assert managed_png.is_file() and managed_png.suffix == ".png"
    assert not managed_svg.exists()
    updated_text = desk_path.read_text(encoding="utf-8")
    assert f"Icon={managed_png}" in updated_text
    assert "MimeType=text/plain;" in updated_text
    assert "[Desktop Action New]" in updated_text

    # 4. Preview & uninstall cleans up managed icon too
    prev = preview_uninstall(db, "bin", f"bin:{res['bin_path']}")
    assert str(managed_png) in prev["paths"]
    execute_uninstall_job(Job(id="jico", kind="uninstall", title="ico"), db, "bin", f"bin:{res['bin_path']}", {"trash": False})
    assert not managed_png.exists()

    # 5. Untracked manual binary in ~/.local/bin can get an icon + .desktop via set_bin_icon
    manual_bin = bin_dir / "manual-cli"
    manual_bin.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    os.chmod(manual_bin, 0o755)
    m_res = manage_bin_action(db, str(manual_bin), "set_icon", icon=str(new_png), create_desktop=True, app_name="Manual Tool")
    assert Path(m_res["desktop_file"]).is_file()
    assert Path(m_res["icon"]).is_file()
    ctx = inspect_bin_icon_context(db, str(manual_bin))
    assert ctx["has_custom_icon"] is True
    assert ctx["app_name"] == "Manual Tool"

    # 6. Validation errors on unsupported extension or missing icon file
    with pytest.raises(FileNotFoundError):
        install_to_bin(db=db, source_path=str(src_bin), cmd_name="bad1", bin_dir=str(bin_dir), icon="/no/such/icon.png")
    bad_txt = tmp_path / "not_icon.txt"
    bad_txt.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError):
        set_bin_icon(db, str(manual_bin), icon=str(bad_txt))
