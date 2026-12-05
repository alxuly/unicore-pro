""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_WINDOWS = re.compile(r'([A-Za-z]):[\\/](.*)')


def windows_to_wsl(text: str) -> str:
    match = _WINDOWS.fullmatch(text or '')
    if not match:
        return text
    rest = match.group(2).replace('\\', '/').strip('/')
    return '/mnt/' + match.group(1).lower() + ('/' + rest if rest else '')


def _disk_case(path: str) -> str:
    """Under /mnt/<drive>/: every part spelled as on disk (a part that is not found keeps its spelling)."""
    match = re.match(r'(/mnt/[a-zA-Z])(/.*)?$', path)
    if not match:
        return path
    return fix_case(match.group(1).lower(), match.group(2) or '')


def fix_case(current: str, rest: str) -> str:
    """`current` + `rest`, each part of `rest` spelled as listed on disk when it differs only in case."""
    sep = '/' if current.startswith('/') else os.sep
    for part in rest.split('/'):
        if not part:
            continue
        try:
            names = os.listdir(current)
        except OSError:
            names = []
        if part not in names:
            folded = [name for name in names if name.casefold() == part.casefold()]
            if len(folded) == 1:
                part = folded[0]
        current = current + sep + part
    return current


def canonical_text(text: str) -> str:
    """The canonical spelling of a stored root (no checks that it exists; nothing is resolved but the case)."""
    if not isinstance(text, str) or not text:
        return text
    if sys.platform == 'win32':
        return text
    # «…/unicore-R4.3.37/C:\\Users\\…»: a Windows path once taken as a relative name inside a release folder
    inner = re.search(r'/([A-Za-z]:\\.*)$', text)
    if inner:
        text = windows_to_wsl(inner.group(1))
    elif _WINDOWS.fullmatch(text):
        text = windows_to_wsl(text)
    return _disk_case(text)


def canonical(path) -> Path:
    """A project folder as it should be stored: absolute, resolved, one spelling."""
    text = os.path.expanduser(str(path))
    if sys.platform != 'win32' and _WINDOWS.fullmatch(text):
        text = windows_to_wsl(text)
    resolved = Path(text).resolve()
    if sys.platform == 'win32':
        return resolved
    return Path(_disk_case(str(resolved)))
