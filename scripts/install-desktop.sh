#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_BIN="${HOME}/.local/bin"
APPS_DIR="${HOME}/.local/share/applications"
ICONS_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "${LOCAL_BIN}" "${APPS_DIR}" "${ICONS_DIR}"

cat > "${LOCAL_BIN}/archvault" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\$PYTHONPATH}"
exec /usr/bin/python3 -m archvault "\$@"
EOF
chmod 0755 "${LOCAL_BIN}/archvault"

cp "${REPO_DIR}/archvault/assets/archvault.svg" "${ICONS_DIR}/archvault.svg"

cat > "${APPS_DIR}/archvault.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=ArchVault
GenericName=Arch Package, Curl & Bin Manager
Comment=Track, visualize, install from curl, and manage Pacman, Yay/AUR, Flatpak, toolchains, and bin apps
Exec=${LOCAL_BIN}/archvault
Icon=archvault
Terminal=false
Categories=System;PackageManager;
StartupWMClass=archvault
Keywords=arch;pacman;yay;aur;flatpak;curl;bin;appimage;
EOF
chmod 0755 "${APPS_DIR}/archvault.desktop"

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "${APPS_DIR}/archvault.desktop"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "${APPS_DIR}" || true
fi

echo "Installed ${LOCAL_BIN}/archvault and ${APPS_DIR}/archvault.desktop"
