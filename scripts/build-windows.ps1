# unicore pro for Windows, without GitHub Actions: an installer (.exe, NSIS) and an .msi in
# src-tauri\target\release\bundle\. Run from PowerShell:
#     powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1
# or double-click scripts\BUILD-WINDOWS.cmd. It installs nothing itself: if something is missing it says what and
# how, and stops. Unsigned: Windows SmartScreen asks once («Подробнее» → «Выполнить в любом случае»).
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')

$need = @()
if (-not (Get-Command node -ErrorAction SilentlyContinue)) { $need += 'Node.js 22:  winget install OpenJS.NodeJS.LTS' }
if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) { $need += 'Rust:  winget install Rustlang.Rustup   (потом откройте новый PowerShell)' }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { $need += 'uv:  winget install astral-sh.uv' }
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$msvc = (Test-Path $vswhere) -and (& $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath)
if (-not $msvc) { $need += 'Средства сборки C++:  winget install Microsoft.VisualStudio.2022.BuildTools --override "--quiet --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"' }
if ($need.Count) {
  Write-Host 'Для сборки не хватает:'
  $need | ForEach-Object { Write-Host "  - $_" }
  Write-Host 'Поставьте это и запустите скрипт снова.'
  exit 1
}

Write-Host '1/4  Собираю движок [unicore] (engine\)...'
npm ci --no-audit --no-fund; npm run build
uv run --no-project --python 3.13 python scripts\sync_core.py --wheel
if ($LASTEXITCODE) { throw 'Не удалось собрать пакет ядра' }

Write-Host '2/4  Ставлю зависимости окна (npm ci)...'
npm ci --no-audit --no-fund
if ($LASTEXITCODE) { throw 'npm ci не прошёл' }

Write-Host '3/4  Собираю приложение - 10-20 минут...'
Set-Content -Path src-tauri\tauri.updater.json -Value '{}' -Encoding ascii     # без канала автообновлений: его ключа здесь нет
npx tauri build --bundles nsis,msi --config src-tauri\tauri.updater.json
if ($LASTEXITCODE) { throw 'Сборка не прошла' }

$setup = Get-ChildItem src-tauri\target\release\bundle\nsis\*.exe | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$msi = Get-ChildItem src-tauri\target\release\bundle\msi\*.msi -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
Remove-Item -Recurse -Force $core -ErrorAction SilentlyContinue
Write-Host "4/4  Готово:"
Write-Host "     установщик: $($setup.FullName)"
if ($msi) { Write-Host "     msi:        $($msi.FullName)" }
Write-Host 'При первом запуске SmartScreen: «Подробнее» -> «Выполнить в любом случае» (сборка без подписи).'
explorer.exe /select,"$($setup.FullName)"
