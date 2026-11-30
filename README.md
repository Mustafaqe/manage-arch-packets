# ArchVault

Unified Arch Linux desktop app to **track**, **visualize**, **install via curl**, **put any app into bin**, and **safely uninstall** software across every package source.

## Features

- **Multi-Source Inventory & Visualizations**
  - **Pacman & CachyOS** official repositories (`pyalpm` with CLI fallback): explicit, dependency, orphan detection, dependency graphs, and binary lists.
  - **Yay / AUR** foreign & AUR-cached packages.
  - **Flatpak**, **Cargo**, **uv**, **pipx** (including broken Python venv detection), **npm global**, **Go bin** (`go version -m`), **`~/.local/bin`**, **`/usr/local/bin`**, **`~/.local/opt`**, **`/opt`**, **`.desktop` apps**, and custom user-watched directories.
  - Interactive SVG visualizations: Source Donut, Pacman Repo & Reason Breakdown, Top Largest Apps across all sources, and 60-day Install/Upgrade/Uninstall Timeline.
- **Curl Studio**
  - Paste a **GitHub `owner/repo`**, **direct download URL** (binary, AppImage, `.tar.gz`, `.tar.xz`, `.tar.zst`, `.zip`, `.7z`), or **`curl ... | sh` command**.
  - Inspect GitHub release assets ranked for Linux `x86_64`, download with live progress + SHA-256, extract archives, select executable binaries, and install cleanly into `~/.local/opt` + `~/.local/bin` (or `/usr/local/bin` via `pkexec`).
  - **Script Safety Audit**: downloads `curl | sh` scripts for inspection before execution, scans for `sudo` / `rm -rf` / shell RC edits, streams live output, and snapshots before/after bin directories.
- **Bin Manager**
  - Drag & drop from KDE Dolphin or pick any local binary, AppImage, script (`.sh`/`.py`/`.js`), archive, or app folder.
  - Supports Copy, Move, Symlink, `~/.local/opt` + Symlink, or executable wrapper + optional `.desktop` menu launcher.
  - Quick promote executables from `~/go/bin`, `~/.cargo/bin`, `/opt`, or `.desktop` apps into `~/.local/bin`.
- **Download & Uninstall Tracking**
  - Combines `/var/log/pacman.log` history with SQLite tracking (`~/.local/share/archvault/archvault.db`) and automatic snapshot diffing.
  - Pre-uninstall impact preview (`pacman -Rsp`), critical package guards, Freedesktop Trash recovery option, and full backup manifest export.

## Launch

```bash
archvault            # Native PyQt6 QtWebEngine desktop window
archvault --browser  # Open in default web browser
archvault --headless # Run local API server only
```

## Install 
```bash
cd scripts
./install-desktop.sh
