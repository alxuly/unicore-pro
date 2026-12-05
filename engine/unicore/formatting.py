"""/format: the files the agent changed in this session, through the usual formatter of their language.

Only on request (never after each edit: the agent's next edit would no longer find the text it wrote).
Formatters: ruff format (Python), prettier (JS/TS/CSS/JSON/Markdown/YAML/HTML), gofmt (Go), rustfmt (Rust) —
programs on PATH or installed by /doctor+, never the project's own binaries (node_modules/.bin is project code).
A prettier configuration written in JavaScript (or named in package.json) is code too: then prettier is not run
and /format says why. Before formatting, a project snapshot is taken (/backup), so the change can be rolled back.
"""
import json
import os
from pathlib import Path
import subprocess

from .diagnostics import _which, _environment, _under, ruff_program

PRETTIER = ('.js', '.mjs', '.cjs', '.jsx', '.ts', '.tsx', '.mts', '.cts', '.css', '.scss', '.less', '.json',
            '.md', '.markdown', '.yaml', '.yml', '.html', '.vue', '.graphql')
_PRETTIER_CODE = ('prettier.config.js', 'prettier.config.cjs', 'prettier.config.mjs', 'prettier.config.ts',
                  '.prettierrc.js', '.prettierrc.cjs', '.prettierrc.mjs', '.prettierrc.ts')
_PRETTIER_DATA = ('.prettierrc', '.prettierrc.json', '.prettierrc.json5', '.prettierrc.yaml', '.prettierrc.yml',
                  '.prettierrc.toml')
TIMEOUT = 30


def _prettier_refusal(path, root):
    """Why prettier must not run for this file (its configuration would run project code), or None."""
    folder = Path(path).parent
    while True:
        for name in _PRETTIER_CODE:
            if (folder / name).exists():
                return 'настройки prettier в ' + name + ' — это код проекта, его не запускаю'
        for name in _PRETTIER_DATA:
            candidate = folder / name
            if candidate.is_file():
                try:
                    if 'plugins' in candidate.read_text(encoding='utf-8', errors='replace'):
                        return 'настройки prettier подключают плагины (код), не запускаю'
                except OSError:
                    pass
                return None
        package = folder / 'package.json'
        if package.is_file():
            try:
                data = json.loads(package.read_text(encoding='utf-8'))
                if isinstance(data, dict) and 'prettier' in data:
                    return 'настройки prettier заданы в package.json (могут быть кодом), не запускаю'
            except (OSError, ValueError, UnicodeError):
                pass
        if folder == Path(root) or folder.parent == folder or not _under(folder, root):
            return None
        folder = folder.parent


def formatter_for(path, root):
    """(argv, None) to format the file in place, or (None, why not)."""
    suffix = Path(path).suffix.lower()
    if suffix in ('.py', '.pyi'):
        program = ruff_program(root)
        return ([program, 'format', '--no-cache', '--quiet', str(path)], None) if program else \
            (None, 'нет ruff (ставится из /doctor+)')
    if suffix in PRETTIER:
        program = _which('prettier', root)
        if program is None:
            return None, 'нет prettier (npm i -g prettier)'
        refusal = _prettier_refusal(path, root)
        if refusal:
            return None, refusal
        return [program, '--write', '--log-level', 'warn', str(path)], None
    if suffix == '.go':
        program = _which('gofmt', root)
        return ([program, '-w', str(path)], None) if program else (None, 'нет gofmt')
    if suffix == '.rs':
        program = _which('rustfmt', root)
        return ([program, '--quiet', str(path)], None) if program else (None, 'нет rustfmt (rustup component add rustfmt)')
    return None, 'нет форматтера для ' + (suffix or 'файлов без расширения')


def format_files(root, paths):
    """[(relative path, 'formatted' | 'unchanged' | 'skipped' | 'error', detail)]."""
    root = Path(root).resolve()
    results = []
    for relative in paths:
        path = (root / relative)
        if not _under(path, root) or not path.is_file() or path.is_symlink():
            results.append((relative, 'skipped', 'файла нет'))
            continue
        argv, why = formatter_for(path, root)
        if argv is None:
            results.append((relative, 'skipped', why))
            continue
        try:
            before = path.read_bytes()
            done = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT, cwd=str(root),
                                  env=_environment(), stdin=subprocess.DEVNULL)
            after = path.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            results.append((relative, 'error', type(exc).__name__))
            continue
        if done.returncode != 0:
            said = (done.stderr or done.stdout or '').strip().splitlines()
            results.append((relative, 'error', (said[-1] if said else 'код %d' % done.returncode)[:160]))
        else:
            results.append((relative, 'formatted' if after != before else 'unchanged', os.path.basename(argv[0])))
    return results


def report(results):
    groups = {'formatted': [], 'unchanged': [], 'skipped': [], 'error': []}
    for relative, status, detail in results:
        groups[status].append((relative, detail))
    lines = []
    if groups['formatted']:
        lines.append('Отформатировано: ' + ', '.join(path for path, _ in groups['formatted']))
    if groups['unchanged']:
        lines.append('Уже в порядке: ' + ', '.join(path for path, _ in groups['unchanged']))
    for path, detail in groups['skipped']:
        lines.append('Пропущено ' + path + ': ' + detail)
    for path, detail in groups['error']:
        lines.append('Ошибка в ' + path + ': ' + detail + ' (файл не изменён форматтером, если в нём ошибка синтаксиса)')
    return '\n'.join(lines) or 'Нечего форматировать.'


def command(tui, arguments):
    """/format [путь ...]: without arguments, the files the agent changed in this session."""
    core = tui._core_tools() if callable(getattr(tui, '_core_tools', None)) else None
    if core is None:
        tui.notice('/format недоступна в этом запуске.')
        return True
    if getattr(getattr(tui, 'state', None), 'busy', False):
        tui.notice('Дождитесь конца задачи: агент сейчас может править эти же файлы.')
        return True
    words = (arguments or '').split()
    if words:
        paths = words
    else:
        manager = getattr(core, 'diagnostics', None)
        paths = list(getattr(manager, 'touched', ()) or ())
        if not paths:
            tui.notice('Агент ещё не менял файлы в этой сессии. Отформатировать конкретный: /format путь/к/файлу')
            return True
    snapshots = getattr(core, 'snapshots', None)
    if snapshots is not None:
        try:
            snapshots.take('перед /format')
        except Exception:  # noqa: BLE001 - a missing snapshot must not block formatting; /undo is not involved
            pass
    text = report(format_files(core.root, paths))
    tui.notice(text + ('\nОткатить: /backup → «перед /format».' if 'Отформатировано' in text and snapshots is not None else ''))
    return True
