# GEMINI.md

Workspace-specific instructions for Gemini / Antigravity when working in `Manage-packtes-manager` (**ArchVault**).

## Frontend & Runtime Context

- **Embedded Web Runtime**: The desktop window uses `PyQt6.QtWebEngineWidgets.QWebEngineView` backed by QtWebEngine **Chromium 140** on KDE Plasma Wayland (`archvault/desktop_window.py`), with `--browser` fallback to the user's default browser.
- **Modern Web Standards**:
  - When modifying `archvault/static/index.html`, `archvault/static/styles.css`, or `archvault/static/app.js`, consult the `modern-web-guidance` skill before editing HTML/CSS/JS.
  - Keep graceful fallbacks for features newer than Chromium 140 or optional across browsers (e.g., `closedBy` light-dismiss pointer fallback, `scrollbar-color` with `::-webkit-scrollbar` fallback, `light-dark()` with `prefers-color-scheme` fallback, `ariaNotify()` live-region fallback, and `:user-invalid` validation sync).
  - Do not introduce external CDN scripts/styles or Node build tooling unless explicitly requested; the app is designed to run fully offline on localhost.

## Testing & System-Safety Rules

- **Isolate tests from live user state**: Unit and API tests in `tests/` must pass temporary SQLite paths (`tmp_path`) to `Database(...)` and `monkeypatch` `LOCAL_BIN_DIR`, `LOCAL_OPT_DIR`, `LOCAL_APPS_DIR`, `STAGING_DIR`, and `HOME` when testing installers or uninstallers. Never mutate real `/usr/local/bin`, `~/.local/bin`, or system `pacman` state during automated tests.
- **Live GUI checks**: When verifying UI changes after editing `archvault/static/` or `archvault/desktop_window.py`, verify both `pytest` and a headless/offscreen or `QWebEngineView` console-error smoke check so zero JavaScript errors or HTTP 404s occur.
- **Keep `AGENTS.md` and `GEMINI.md` aligned**: Update module descriptions or verification commands in `AGENTS.md` whenever new endpoints, scanners, or test suites are added.
