"""Local Flask API and static UI server for ArchVault."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

from .db import Database
from .scale import detect_system_scale, resolve_scale_state
from .installers import (
    STAGING_DIR,
    JobManager,
    clean_pacman_orphans_job,
    discover_executables_in_path,
    execute_uninstall_job,
    fetch_curl_script_preview,
    inspect_curl_input,
    install_pacman_aur_job,
    install_to_bin,
    manage_bin_action,
    preview_uninstall,
    run_curl_script_job,
    sanitize_cmd_name,
    search_pacman_aur_packages,
    stage_curl_download_job,
)
from .scanners import check_available_updates, detect_file_kind, parse_pacman_history, scan_all

STATIC_DIR = Path(__file__).parent / "static"


def create_app(
    db: Database | None = None,
    pick_path_callback: Callable[[str], str] | None = None,
    scale_info_callback: Callable[[], dict[str, Any]] | None = None,
    apply_scale_callback: Callable[[dict[str, Any]], None] | None = None,
) -> Flask:
    """Create and configure the Flask application."""
    app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
    database = db or Database()
    jobs = JobManager()

    def get_scale_payload() -> dict[str, Any]:
        settings = database.get_settings()
        if scale_info_callback is not None:
            sys_info = scale_info_callback()
            desktop_runtime = bool(sys_info.get("desktop_runtime", True))
        else:
            sys_info = detect_system_scale(probe_gsettings=True)
            desktop_runtime = False
        return resolve_scale_state(settings, sys_info, desktop_runtime=desktop_runtime)

    cache_lock = threading.Lock()
    inventory_cache: dict[str, Any] = {"data": None, "gen": 0}

    def invalidate_cache() -> None:
        with cache_lock:
            inventory_cache["data"] = None
            inventory_cache["gen"] += 1

    def get_inventory(refresh: bool = False) -> dict[str, Any]:
        with cache_lock:
            if not refresh and inventory_cache["data"] is not None:
                return inventory_cache["data"]
            start_gen = inventory_cache["gen"]
        data = scan_all(database, sync_snapshots=True)
        with cache_lock:
            if inventory_cache["gen"] == start_gen:
                inventory_cache["data"] = data
        return data

    def start_cached_job(kind: str, title: str, fn: Callable[[Any], dict[str, Any] | None]) -> Any:
        def _wrapped(job: Any) -> dict[str, Any] | None:
            try:
                return fn(job)
            finally:
                invalidate_cache()

        return jobs.start_job(kind, title, _wrapped)

    @app.get("/")
    def index() -> Response:
        return send_from_directory(str(STATIC_DIR), "index.html")

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return send_from_directory(str(Path(__file__).parent / "assets"), "archvault.svg", mimetype="image/svg+xml")

    @app.get("/api/health")
    def api_health() -> Response:
        return jsonify({"ok": True, "app": "ArchVault"})

    @app.get("/api/inventory")
    def api_inventory() -> Response:
        refresh = request.args.get("refresh") == "1"
        data = get_inventory(refresh=refresh)
        return jsonify(
            {
                **data,
                "settings": database.get_settings(),
                "system_scale": get_scale_payload(),
            }
        )

    @app.get("/api/history")
    def api_history() -> Response:
        limit = min(2000, max(50, int(request.args.get("limit", 600))))
        pac = parse_pacman_history(limit=limit)
        db_events = database.list_events(limit=limit)

        merged: list[dict[str, Any]] = []
        for ev in db_events:
            merged.append(
                {
                    "timestamp": ev["timestamp"],
                    "action": ev["action"],
                    "source": ev["source"],
                    "name": ev["name"],
                    "version": ev["version"],
                    "size_bytes": ev["size_bytes"],
                    "details": ev["details"],
                    "origin": "archvault",
                }
            )
        for ev in pac["events"]:
            merged.append({**ev, "origin": "pacman.log"})

        merged.sort(key=lambda x: x["timestamp"], reverse=True)

        # Merge daily counts from ArchVault events into daily timeline
        daily_map: dict[str, dict[str, int]] = {
            row["date"]: dict(row) for row in pac["daily_counts"]
        }
        custom_totals = {"curl_download": 0, "curl_script": 0, "bin_added": 0, "bin_removed": 0, "detected_install": 0, "detected_remove": 0}
        extra_removed = 0
        for ev in db_events:
            act = ev["action"]
            if act in custom_totals:
                custom_totals[act] += 1
            day = ev["timestamp"][:10]
            bucket = daily_map.setdefault(day, {"date": day, "installed": 0, "upgraded": 0, "removed": 0}) if day else None
            if act in ("curl_download", "curl_script", "bin_added", "detected_install"):
                if bucket is not None:
                    bucket["installed"] += 1
            elif act in ("bin_removed", "detected_remove"):
                if bucket is not None:
                    bucket["removed"] += 1
            elif act == "removed" and ev["source"] not in ("pacman", "aur"):
                extra_removed += 1
                if bucket is not None:
                    bucket["removed"] += 1

        daily_counts = [daily_map[k] for k in sorted(daily_map.keys())[-60:]]
        merged_totals = {
            **pac["totals"],
            "removed": pac["totals"]["removed"] + extra_removed,
            **custom_totals,
        }
        return jsonify(
            {
                "events": merged[:limit],
                "daily_counts": daily_counts,
                "totals": merged_totals,
            }
        )

    @app.get("/api/updates")
    def api_updates() -> Response:
        return jsonify(check_available_updates())

    @app.get("/api/settings")
    def api_get_settings() -> Response:
        return jsonify(database.get_settings())

    @app.post("/api/settings")
    def api_update_settings() -> Response:
        body = request.get_json(silent=True) or {}
        updated = database.update_settings(body)
        if apply_scale_callback is not None:
            apply_scale_callback(updated)
        return jsonify(updated)

    @app.get("/api/system/scale")
    def api_system_scale() -> Response:
        return jsonify(get_scale_payload())

    @app.get("/api/custom-sources")
    def api_list_custom_sources() -> Response:
        return jsonify({"sources": database.list_custom_sources()})

    @app.post("/api/custom-sources")
    def api_add_custom_source() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        path = (body.get("path") or "").strip()
        label = (body.get("label") or "").strip()
        kind = (body.get("kind") or "bin_dir").strip()
        if not path or not Path(path).expanduser().is_dir():
            return jsonify({"error": "Directory does not exist."}), 400
        created = database.add_custom_source(label=label, path=path, kind=kind)
        invalidate_cache()
        return jsonify(created)

    @app.delete("/api/custom-sources/<int:source_id>")
    def api_delete_custom_source(source_id: int) -> Response:
        database.remove_custom_source(source_id)
        invalidate_cache()
        return jsonify({"ok": True})

    @app.post("/api/curl/inspect")
    def api_curl_inspect() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        raw = body.get("input") or ""
        try:
            return jsonify(inspect_curl_input(raw))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/curl/download")
    def api_curl_download() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        if not url:
            return jsonify({"error": "URL is required."}), 400
        job = jobs.start_job("curl-download", f"Download {Path(url).name or url}", lambda j: stage_curl_download_job(j, url))
        return jsonify({"job_id": job.id})

    @app.post("/api/curl/fetch-script")
    def api_curl_fetch_script() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        try:
            return jsonify(fetch_curl_script_preview(url))
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/curl/run-script")
    def api_curl_run_script() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        script = body.get("script") or ""
        shell = body.get("shell") or "bash"
        extra_args = body.get("extra_args") or ""
        if not script.strip():
            return jsonify({"error": "Script content cannot be empty."}), 400
        job = start_cached_job(
            "curl-script",
            f"Run installer script ({Path(url).name or 'script'})",
            lambda j: run_curl_script_job(j, database, url=url, script_text=script, shell=shell, extra_args=extra_args),
        )
        return jsonify({"job_id": job.id})

    @app.post("/api/bin/inspect-local")
    def api_bin_inspect_local() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        raw_path = (body.get("path") or "").strip()
        if not raw_path:
            return jsonify({"error": "Path is required."}), 400
        p = Path(raw_path).expanduser().resolve()
        if not p.exists():
            return jsonify({"error": f"Path not found: {p}"}), 404
        kind = detect_file_kind(p)
        cands = discover_executables_in_path(p) if p.is_dir() else []
        return jsonify(
            {
                "path": str(p),
                "name": p.name,
                "kind": kind,
                "is_dir": p.is_dir(),
                "suggested_cmd": sanitize_cmd_name(cands[0]["suggested_cmd"] if cands else p.name),
                "candidates": cands,
            }
        )

    @app.post("/api/bin/upload")
    def api_bin_upload() -> tuple[Response, int] | Response:
        if "file" not in request.files:
            return jsonify({"error": "No file uploaded."}), 400
        f = request.files["file"]
        if not f.filename:
            return jsonify({"error": "Missing filename."}), 400
        stage_dir = STAGING_DIR / f"upload-{uuid.uuid4().hex[:8]}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(f.filename).name
        dest = stage_dir / safe_name
        f.save(dest)
        os.chmod(dest, 0o755)
        return jsonify(
            {
                "path": str(dest),
                "name": safe_name,
                "kind": detect_file_kind(dest),
                "suggested_cmd": sanitize_cmd_name(safe_name),
            }
        )

    @app.post("/api/bin/install")
    def api_bin_install() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        try:
            res = install_to_bin(
                db=database,
                source_path=body["source_path"],
                cmd_name=body["cmd_name"],
                bin_dir=body.get("bin_dir"),
                method=body.get("method", "copy"),
                source_type=body.get("source_type", "local"),
                source_url=body.get("source_url", ""),
                sha256=body.get("sha256", ""),
                version=body.get("version", ""),
                app_name=body.get("app_name", ""),
                create_desktop=bool(body.get("create_desktop", False)),
                terminal_app=bool(body.get("terminal_app", False)),
                opt_folder_name=body.get("opt_folder_name", ""),
                extracted_root=body.get("extracted_root", ""),
            )
            invalidate_cache()
            return jsonify(res)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/bin/action")
    def api_bin_action() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        try:
            res = manage_bin_action(
                db=database,
                bin_path=body["bin_path"],
                action=body["action"],
                new_name=body.get("new_name", ""),
                target_bin_dir=body.get("target_bin_dir", ""),
            )
            invalidate_cache()
            return jsonify(res)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/system/pick-path")
    def api_pick_path() -> Response:
        body = request.get_json(silent=True) or {}
        mode = body.get("mode", "file")  # 'file' or 'dir'
        if pick_path_callback is not None:
            chosen = pick_path_callback(mode)
            return jsonify({"path": chosen})

        chosen = ""
        if shutil.which("kdialog"):
            args = ["kdialog", "--getexistingdirectory" if mode == "dir" else "--getopenfilename", str(Path.home())]
            res = subprocess.run(args, capture_output=True, text=True, check=False)
            if res.returncode == 0:
                chosen = res.stdout.strip()
        elif shutil.which("zenity"):
            args = ["zenity", "--file-selection"] + (["--directory"] if mode == "dir" else [])
            res = subprocess.run(args, capture_output=True, text=True, check=False)
            if res.returncode == 0:
                chosen = res.stdout.strip()
        return jsonify({"path": chosen})

    @app.post("/api/system/open-path")
    def api_open_path() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        raw = (body.get("path") or "").strip()
        if not raw:
            return jsonify({"error": "Path required"}), 400
        p = Path(raw).expanduser()
        target = p if p.is_dir() else p.parent
        if not target.exists():
            return jsonify({"error": "Target path does not exist"}), 404
        subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return jsonify({"ok": True})

    @app.post("/api/uninstall/preview")
    def api_uninstall_preview() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        try:
            extra = body.get("options") or body.get("extra") or {}
            res = preview_uninstall(database, body["source"], body["id"], extra=extra)
            return jsonify(res)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/uninstall/execute")
    def api_uninstall_execute() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        source = body.get("source")
        item_id = body.get("id")
        options = body.get("options") or {}
        if not source or not item_id:
            return jsonify({"error": "source and id are required"}), 400
        job = start_cached_job(
            "uninstall",
            f"Uninstall {item_id}",
            lambda j: execute_uninstall_job(j, database, source=source, item_id=item_id, options=options),
        )
        return jsonify({"job_id": job.id})

    @app.post("/api/pacman/clean-orphans")
    def api_clean_orphans() -> Response:
        job = start_cached_job(
            "clean-orphans",
            "Clean Pacman orphan packages",
            lambda j: clean_pacman_orphans_job(j, database),
        )
        return jsonify({"job_id": job.id})

    @app.get("/api/pacman/search")
    def api_pacman_search() -> Response:
        q = request.args.get("q", "")
        return jsonify({"results": search_pacman_aur_packages(q)})

    @app.post("/api/pacman/install")
    def api_pacman_install() -> tuple[Response, int] | Response:
        body = request.get_json(silent=True) or {}
        pkg_name = (body.get("name") or "").strip()
        repo = (body.get("repo") or "").strip()
        if not pkg_name:
            return jsonify({"error": "Package name required"}), 400
        job = start_cached_job(
            "pacman-install",
            f"Install {pkg_name}",
            lambda j: install_pacman_aur_job(j, database, pkg_name=pkg_name, repo=repo),
        )
        return jsonify({"job_id": job.id})

    @app.get("/api/jobs/<job_id>")
    def api_job_status(job_id: str) -> tuple[Response, int] | Response:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        return jsonify(job.snapshot())

    @app.get("/api/jobs/<job_id>/stream")
    def api_job_stream(job_id: str) -> Response:
        return Response(
            stream_with_context(jobs.stream_sse(job_id)),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/export")
    def api_export() -> Response:
        inv = get_inventory(refresh=False)
        items = inv["items"]
        manifest = {
            "app": "ArchVault",
            "pacman_explicit": sorted([i["name"] for i in items if i["source"] == "pacman" and i["install_reason"] == "explicit"]),
            "aur_packages": sorted([i["name"] for i in items if i["source"] == "aur"]),
            "flatpak_apps": sorted([i["details"].get("app_id", i["name"]) for i in items if i["source"] == "flatpak"]),
            "cargo_crates": sorted([i["name"] for i in items if i["source"] == "cargo"]),
            "uv_tools": sorted([i["name"] for i in items if i["source"] == "uv"]),
            "pipx_packages": sorted([i["name"] for i in items if i["source"] == "pipx"]),
            "npm_global": sorted([i["name"] for i in items if i["source"] == "npm"]),
            "go_bins": sorted([i["name"] for i in items if i["source"] == "go"]),
            "tracked_curl_and_bin": inv["tracked_apps"],
        }
        return Response(
            json.dumps(manifest, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": "attachment; filename=archvault-backup-manifest.json"},
        )

    return app
