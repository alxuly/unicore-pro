#!/bin/bash
# unicore pro for Linux, without GitHub Actions: a .deb and an .AppImage in src-tauri/target/release/bundle/.
# Run from anywhere: bash ~/unicore-pro/scripts/build-linux.sh
# It installs nothing itself: if something is missing it says what and how, and stops.
set -euo pipefail
cd "$(dirname "$0")/.."

need=()
command -v node >/dev/null 2>&1 || need+=("Node.js 22:  https://nodejs.org (или пакет nodejs вашего дистрибутива)")
command -v cargo >/dev/null 2>&1 || need+=("Rust:  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh")
command -v uv >/dev/null 2>&1 || need+=("uv:  curl -LsSf https://astral.sh/uv/install.sh | sh")
pkg-config --exists webkit2gtk-4.1 2>/dev/null || need+=("WebKitGTK:  sudo apt install libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev patchelf   (Fedora: sudo dnf install webkit2gtk4.1-devel libappindicator-gtk3-devel librsvg2-devel)")
if ((${#need[@]})); then
  echo "Для сборки не хватает:"
  printf '  • %s\n' "${need[@]}"
  echo "Поставьте это и запустите скрипт снова."
  exit 1
fi

echo "1/4  Собираю движок [unicore] (engine/)…"
npm ci --no-audit --no-fund && npm run build
python3 scripts/sync_core.py --wheel

echo "2/4  Ставлю зависимости окна (npm ci)…"
npm ci --no-audit --no-fund

echo "3/4  Собираю приложение — 5–15 минут…"
echo '{}' > src-tauri/tauri.updater.json        # без канала автообновлений: его ключа здесь нет
npx tauri build --bundles deb,appimage --config src-tauri/tauri.updater.json

echo "4/4  Готово:"
ls -1 src-tauri/target/release/bundle/deb/*.deb src-tauri/target/release/bundle/appimage/*.AppImage 2>/dev/null | sed 's/^/     /'
echo "Установка: sudo apt install ./<файл>.deb   или   chmod +x <файл>.AppImage && ./<файл>.AppImage"
