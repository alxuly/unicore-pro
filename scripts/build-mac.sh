#!/bin/bash
# unicore pro for this Mac, without GitHub Actions: a signed .dmg in src-tauri/target/release/bundle/dmg/.
# Run from anywhere: bash ~/unicore-pro/scripts/build-mac.sh
# It installs nothing itself: if something is missing it says what and how, and stops.
#
# Signing, chosen by what this Mac has (no password ever passes through this script):
#   • a «Developer ID Application» certificate in the keychain (Apple Developer, $99/year) → signed with it;
#     and when notarization credentials are stored once with
#         xcrun notarytool store-credentials unicore-notary --apple-id <почта> --team-id <TEAMID>
#     (it asks for an app-specific password itself) → notarized and stapled: opens on any Mac without warnings;
#   • no certificate → ad-hoc signature: runs here; on another Mac it has to be allowed once
#     (System Settings → Privacy & Security → «Open Anyway»).
set -euo pipefail
cd "$(dirname "$0")/.."

need=()
xcode-select -p >/dev/null 2>&1 || need+=("Xcode Command Line Tools:  xcode-select --install")
command -v node >/dev/null 2>&1 || need+=("Node.js 22:  brew install node   (или установщик с nodejs.org)")
command -v cargo >/dev/null 2>&1 || need+=("Rust:  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh   (потом откройте новый Терминал)")
command -v uv >/dev/null 2>&1 || need+=("uv:  curl -LsSf https://astral.sh/uv/install.sh | sh")
command -v gh >/dev/null 2>&1 || need+=("GitHub CLI:  brew install gh   и   gh auth login")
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

identity=$(security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(Developer ID Application: [^"]*\)".*/\1/p' | head -1)
if [ -n "$identity" ]; then
  export APPLE_SIGNING_IDENTITY="$identity"
  echo "     Подпись: $identity"
else
  export APPLE_SIGNING_IDENTITY="-"
  echo "     Подпись: ad-hoc (сертификата Developer ID в связке ключей нет)"
fi

echo "3/4  Собираю приложение — 5–15 минут…"
echo '{}' > src-tauri/tauri.updater.json        # без канала автообновлений: его ключа здесь нет
npx tauri build --config src-tauri/tauri.updater.json

dmg=$(ls -t src-tauri/target/release/bundle/dmg/*.dmg | head -1)
app=$(ls -d src-tauri/target/release/bundle/macos/*.app | head -1)
codesign --verify --deep --strict "$app" && echo "     Подпись приложения проверена."

if [ -n "$identity" ]; then
  codesign --force --sign "$identity" --timestamp "$dmg"          # the disk image itself, too
  if xcrun notarytool history --keychain-profile unicore-notary >/dev/null 2>&1; then
    echo "     Отправляю в Apple на нотаризацию (обычно 2–10 минут)…"
    xcrun notarytool submit "$dmg" --keychain-profile unicore-notary --wait
    xcrun stapler staple "$dmg"
    spctl --assess --type open --context context:primary-signature -v "$dmg" && echo "     Gatekeeper принимает: откроется на любом Mac без предупреждений."
  else
    echo "     Нотаризации не было: сохраните доступ один раз —"
    echo "       xcrun notarytool store-credentials unicore-notary --apple-id <почта Apple ID> --team-id <TEAM ID>"
    echo "     (пароль приложения спросит сама), и запустите скрипт снова."
  fi
fi

echo "4/4  Готово: $dmg"
if [ -z "$identity" ]; then
  echo "На другом Mac при первом запуске: Системные настройки → Конфиденциальность и безопасность → «Всё равно открыть»."
  echo "Или после установки:  xattr -dr com.apple.quarantine \"/Applications/unicore pro.app\""
fi
open -R "$dmg"
