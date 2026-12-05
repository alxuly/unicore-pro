"""Bring the engine into the app: the themes (src/lib/themes.json), the window for other devices (the built dist/
into engine/unicore/webui) and, for a release, the engine's wheel (src-tauri/resources/backend/).
Run from the repo root after `npm run build`: python3 scripts/sync_core.py [--wheel]"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'


def main():
    sys.path.insert(0, str(ENGINE))
    from unicore.terminal_ui import THEMES
    try:
        from unicore.terminal_ui import LIGHT_THEMES
    except ImportError:
        LIGHT_THEMES = ()
    themes = [dict(value, key=key, light=key in LIGHT_THEMES) for key, value in THEMES.items() if key != 'host']
    (ROOT / 'src' / 'lib' / 'themes.json').write_text(json.dumps(themes, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print('themes:', len(themes))
    dist = ROOT / 'dist'
    if dist.is_dir():                                   # the same window for a phone's or another computer's browser
        webui = ENGINE / 'unicore' / 'webui'
        shutil.rmtree(webui, ignore_errors=True)
        shutil.copytree(dist, webui)
        print('webui: from dist/')
    if '--wheel' in sys.argv:
        out = ROOT / 'src-tauri' / 'resources' / 'backend'
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        subprocess.run(['uv', 'build', '--wheel', '--out-dir', str(out)], cwd=ENGINE, check=True)
        (out / '.gitignore').unlink(missing_ok=True)
        (out / '.keep').write_text('')
        (out / 'core-version.txt').write_text((ENGINE / 'VERSION').read_text(encoding='utf-8').strip(), encoding='utf-8')
        print('wheel:', [p.name for p in out.iterdir()])


if __name__ == '__main__':
    main()
