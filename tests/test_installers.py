"""Tests for ArchVault curl parser, archive extraction, bin installer, and trash uninstaller."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

import pytest

from archvault.db import Database
from archvault.installers import (
    execute_uninstall_job,
    inspect_curl_input,
    install_to_bin,
    Job,
    manage_bin_action,
    sanitize_cmd_name,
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
