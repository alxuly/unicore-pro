"""Журнал самообучения: every change [unicore] makes to what it knows — memory entries about the person and the
project, the inferred profile of the person — with when, who made it (the agent in a turn, the background review,
the person through /memory or /me, the archive bringing an entry back) and what it replaced. Append-only JSON lines
in the memory folder, local and private like the memory itself; the window of unicore pro shows it (/api/learning).
Never raises: the journal is a view, never a reason for a save to fail."""

import contextlib
import json
import os
import threading
import time
from pathlib import Path

FILE = 'learning.jsonl'
KEEP = 2000                    # newest lines kept; the file is cut back when it grows a quarter past this
_local = threading.local()


@contextlib.contextmanager
def source(name):
    """Who writes during the block (this thread): 'review', 'person', 'archive'; the agent's turn is the default."""
    previous = getattr(_local, 'name', None)
    _local.name = name
    try:
        yield
    finally:
        _local.name = previous


def current():
    return getattr(_local, 'name', None) or 'agent'


def path(base):
    return Path(base) / FILE


def record(base, **fields):
    try:
        target = path(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({'at': round(time.time(), 3), 'source': current(), **fields}, ensure_ascii=False)
        with open(target, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        if target.stat().st_size > 400_000:
            _trim(target)
    except Exception:  # noqa: BLE001 - a view, never a reason for a save to fail
        pass


def _trim(target):
    lines = target.read_text(encoding='utf-8', errors='replace').splitlines()
    if len(lines) > KEEP * 5 // 4:
        temporary = target.with_suffix('.tmp')
        temporary.write_text('\n'.join(lines[-KEEP:]) + '\n', encoding='utf-8')
        os.replace(temporary, target)


def read(base, limit=300):
    """The newest entries first."""
    try:
        lines = path(base).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
        if len(out) >= limit:
            break
    return out
