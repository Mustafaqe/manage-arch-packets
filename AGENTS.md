# AGENTS.md

Project context and engineering conventions for **ArchVault** (`Manage-packtes-manager`), an Arch Linux / CachyOS desktop application for tracking, visualizing, installing via `curl`, managing `bin` executables, and safely uninstalling packages across all sources.

## Tech Stack & Environment

- **OS Target**: Arch Linux / CachyOS (KDE Plasma Wayland, `polkit-kde-authentication-agent-1`).
- **Backend**: Python 3 (`Flask` local HTTP/SSE API, `sqlite3` persistence, `pyalpm` with `pacman` CLI fallback).
- **Desktop Shell**: `PyQt6` + `PyQt6-WebEngine` (`QWebEngineView`), also runnable via `--browser` or `--headless`.
- **Frontend**: Vanilla semantic HTML/CSS/JS served directly from `archvault/static/` with zero JS build step or external CDN dependencies.
- **User Data & Cache**:
  - SQLite DB: `~/.local/share/archvault/archvault.db`
  - Curl/upload staging: `~/.cache/archvault/staging/`
  - Installed launcher: `~/.local/bin/archvault` and `~/.local/share/applications/archvault.desktop`
  - Managed bin app icons: `~/.local/share/icons/archvault/`

## Repository Layout

- `archvault/__init__.py` — Version and app identity constants (`APP_NAME`, `APP_ID`).
- `archvault/__main__.py` — Module entry point (`python3 -m archvault`).
- `archvault/main.py` — CLI parser (`--browser`, `--headless`, `--port`), localhost `werkzeug` server bootstrap, and Qt window launch.
- `archvault/desktop_window.py` — `PyQt6` window (`_DropWebView` for Dolphin drag-drop paths, `_DialogBridge` for native `QFileDialog`, `_ScaleBridge` for `QWebEngineView` UI zoom & live screen DPI tracking, `_ExternalSafePage` opening external links via `xdg-open`).
- `archvault/scale.py` — UI scale normalization, KDE/desktop main scale detection (`kwinoutputconfig.json`, `kdeglobals`, `kcmfonts`, Qt screen DPR/DPI), and effective scale resolution.
- `archvault/db.py` — `Database` class managing `tracked_apps`, `events`, `snapshots`, `custom_sources`, and `settings` tables.
- `archvault/scanners.py` — Read-only scanners for `pacman`/`cachyos`, `aur` (`yay`), `flatpak`, `cargo`, `uv`, `pipx`, `npm`, `go`, `~/.local/bin`, `/usr/local/bin`, `~/.local/opt`, `/opt`, `.desktop` apps, `/var/log/pacman.log` history, and update checks.
- `archvault/installers.py` — `JobManager` (async SSE job runner), `curl` URL/GitHub Release/script inspector, archive extraction, `install_to_bin`, `manage_bin_action`, custom bin icon & `.desktop` management (`set_bin_icon`, `inspect_bin_icon_context`, `resolve_icon_asset`), Freedesktop Trash (`move_to_trash`), `preview_uninstall`, `execute_uninstall_job`, orphan cleanup, and `yay`/`pacman` search & install.
- `archvault/server.py` — Flask routes (`/api/inventory`, `/api/history`, `/api/system/scale`, `/api/icon`, `/api/curl/*`, `/api/bin/*`, `/api/uninstall/*`, `/api/pacman/*`, `/api/jobs/<id>/stream`, `/api/export`, etc.) and cached inventory invalidation.
- `archvault/static/` — `index.html`, `styles.css`, `app.js` (inline SVG charts, sortable/responsive tables, native `<dialog>` modals, `popover="manual"` toasts).
- `archvault/assets/archvault.svg` — Application icon.
- `scripts/install-desktop.sh` — Installs `~/.local/bin/archvault`, SVG icon, and validated `.desktop` entry.
- `tests/` — Pytest suite (`test_db.py`, `test_scale.py`, `test_scanners.py`, `test_installers.py`, `test_server.py`).

## Key Invariants & Safety Rules

1. **No blind script execution**: `curl | sh` workflows must always go through `fetch_curl_script_preview` for user inspection before `run_curl_script_job` runs with pre/post snapshots.
2. **Privilege boundaries**: Default bin target is `~/.local/bin`. Only `/usr/local/bin`, `pacman`, and `yay --sudo pkexec` escalate via `pkexec`; never prompt for or store `sudo` passwords.
3. **Safe removals**: Local binary/`opt`/`.desktop` deletions respect `trash_on_remove` via `move_to_trash` unless permanently deleting symlinks or explicitly disabled. `pacman` uninstalls must preview impact with `pacman -Rsp` first and warn on core packages (`_CRITICAL_PACKAGES`).
4. **XSS-safe DOM updates**: Never inject untrusted package descriptions, paths, URLs, logs, or script text via `innerHTML` in `archvault/static/app.js`. Use `el()` / `svgEl()` and `.textContent`.
5. **Read/write separation**: Keep `scanners.py` strictly read-only (only `scan_all` passes snapshot dicts to `db.sync_source_snapshot`) and keep all filesystem/package mutations in `installers.py`.
6. **Desktop launcher integrity**: If `archvault/assets/archvault.svg` or entrypoint behavior changes, re-run `scripts/install-desktop.sh` and ensure `desktop-file-validate` passes cleanly.

## Verification Commands

- Run tests: `python3 -m pytest -v tests`
- Check CLI entrypoint: `/home/mustafa/.local/bin/archvault --help`
- Reinstall desktop integration: `bash scripts/install-desktop.sh`
- Run headless / browser modes during manual testing: `archvault --headless` or `archvault --browser`
