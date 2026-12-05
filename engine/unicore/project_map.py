"""A map of the project for the memory block (29.11 audit, «огромные проекты»).

On a big repository every new session used to start blind: the agent spent its first steps (and the person's tokens)
listing folders and guessing where things are. The map is built without the model — from `git ls-files` or
`rg --files` (fallback: a bounded walk) — and kept for a day in the project's memory folder (MAP.json):

- how many files, which languages (by extension), the biggest top-level folders;
- the files that say how the project is built and checked (README, package.json, pyproject.toml, Makefile, …);
- where tests live.

It is a hint, ~1 KB in the memory block; reading files stays the agent's job.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections import Counter
from pathlib import Path

FRESH = 24 * 3600
LIMIT = 1400
MAX_FILES = 2_000_000
WALK_LIMIT = 20000
KEY_FILES = ('README.md', 'README.rst', 'README', 'package.json', 'pyproject.toml', 'setup.py', 'requirements.txt',
             'Cargo.toml', 'go.mod', 'pom.xml', 'build.gradle', 'build.gradle.kts', 'Makefile', 'CMakeLists.txt',
             'docker-compose.yml', 'Dockerfile', 'tsconfig.json', 'composer.json', 'Gemfile', '.github/workflows',
             'AGENTS.md', 'CLAUDE.md', 'UNICORE.md')
LANGUAGES = {'.py': 'Python', '.ts': 'TypeScript', '.tsx': 'TypeScript', '.js': 'JavaScript', '.jsx': 'JavaScript',
             '.go': 'Go', '.rs': 'Rust', '.java': 'Java', '.kt': 'Kotlin', '.swift': 'Swift', '.cs': 'C#',
             '.cpp': 'C++', '.cc': 'C++', '.c': 'C', '.h': 'C/C++', '.rb': 'Ruby', '.php': 'PHP', '.scala': 'Scala',
             '.dart': 'Dart', '.lua': 'Lua', '.sql': 'SQL', '.sh': 'Shell', '.vue': 'Vue', '.svelte': 'Svelte',
             '.html': 'HTML', '.css': 'CSS', '.scss': 'CSS', '.md': 'Markdown', '.ipynb': 'Notebooks'}
SKIP = {'.git', 'node_modules', '.venv', 'venv', '__pycache__', '.unicore', 'dist', 'build', '.next', 'target'}


def _listing(root: Path, timeout: float = 8.0) -> tuple[list[str], str]:
    for tool, argv in (('git', ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard']),
                       ('rg', ['rg', '--files', '--no-messages', '-0'])):
        if not shutil.which(tool) or (tool == 'git' and not (root / '.git').exists()):
            continue
        try:
            done = subprocess.run(argv, cwd=str(root), capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            names = [name for name in done.stdout.decode('utf-8', 'replace').split('\0') if name][:MAX_FILES]
            return names, tool
    names = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if name not in SKIP and not name.startswith('.')]
        here = os.path.relpath(directory, root).replace(os.sep, '/')
        names += [name if here == '.' else here + '/' + name for name in files]
        if len(names) > WALK_LIMIT:
            return names, 'walk (частично)'
    return names, 'walk'


def build(root) -> dict:
    root = Path(root)
    names, source = _listing(root)
    languages = Counter(LANGUAGES[ext] for ext in (os.path.splitext(name)[1].lower() for name in names) if ext in LANGUAGES)
    folders = Counter(name.split('/', 1)[0] for name in names if '/' in name)
    present = [key for key in KEY_FILES if (root / key).exists()]
    tests = sorted({part for name in names for part in name.split('/')[:-1][:3]
                    if part.lower() in ('test', 'tests', '__tests__', 'spec', 'specs', 'e2e')})[:5]
    return {'at': int(time.time()), 'files': len(names), 'source': source,
            'languages': languages.most_common(6), 'folders': folders.most_common(10), 'key_files': present,
            'tests': tests}


def text(data: dict) -> str:
    if not data or not data.get('files'):
        return ''
    parts = ['Files: %d (%s)' % (data['files'], data.get('source', ''))]
    if data.get('languages'):
        parts.append('Languages: ' + ', '.join('%s %d' % (name, count) for name, count in data['languages']))
    if data.get('folders'):
        parts.append('Biggest folders: ' + ', '.join('%s/ %d' % (name, count) for name, count in data['folders']))
    if data.get('key_files'):
        parts.append('Build and docs: ' + ', '.join(data['key_files']))
    if data.get('tests'):
        parts.append('Tests in: ' + ', '.join(sorted(set(data['tests']))))
    out = '\n'.join('- ' + part for part in parts)
    return out if len(out) <= LIMIT else out[:LIMIT - 1] + '…'


def cached(project_dir: Path, root) -> str:
    """The map text, rebuilt when older than a day (a failure keeps the old one, or none)."""
    path = Path(project_dir) / 'MAP.json'
    data = None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or time.time() - float(data.get('at', 0)) > FRESH:
        try:
            fresh = build(root)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = path.with_name('MAP.json.%d.tmp' % os.getpid())
            temporary.write_text(json.dumps(fresh, ensure_ascii=False), encoding='utf-8')
            os.replace(temporary, path)
            data = fresh
        except OSError:
            pass
    return text(data or {})
