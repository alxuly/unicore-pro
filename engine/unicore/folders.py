""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

NAME = 'folders.json'
KEEP = 30


def _file(state_dir) -> Path:
    return Path(state_dir).expanduser() / NAME


def _data(state_dir) -> dict:
    try:
        data = json.loads(_file(state_dir).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(state_dir, data: dict) -> None:
    target = _file(state_dir)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = target.with_name(NAME + '.%d.tmp' % os.getpid())
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, target)


def read(state_dir) -> list[dict]:
    data = _data(state_dir)
    items = data.get('folders')
    return [item for item in items or () if isinstance(item, dict) and isinstance(item.get('path'), str)
            and item['path'] and len(item['path']) < 4096 and not any(ord(c) < 32 for c in item['path'])]


def remember(state_dir, folder, by='unicore') -> None:
    """Put `folder` first. Best effort: a list that cannot be written never stops a start."""
    if state_dir is None:
        return
    try:
        path = str(Path(folder).expanduser().resolve())
        items = [{'path': path, 'at': int(time.time()), 'by': by}]
        items += [item for item in read(state_dir) if item['path'] != path]
        data = _data(state_dir)
        data.update(version=1, folders=items[:KEEP])          # other keys (the tile places) stay as they are
        _write(state_dir, data)
    except OSError:
        pass


def panel(state_dir, current=None, test_project=None, tiles=9):
    """The projects panel: (tiles, others). tiles = [(path, who, at)] in fixed places: the most recently used
    folders; a folder that newly makes the top takes the place of the tile used longest ago, the rest stay put
    (29.11: «самый старый меняется с проектом что выбрали»). others = [(path, who)] of the remaining folders."""
    data = _data(state_dir)
    items = [item for item in read(state_dir) if os.path.isdir(item['path'])]
    info = {os.path.realpath(item['path']): item for item in items}
    stored = data.get('slots') if isinstance(data.get('slots'), list) else []
    slots, seen = [], set()
    for path in stored:
        if isinstance(path, str) and os.path.realpath(path) in info and os.path.realpath(path) not in seen:
            slots.append(path)
            seen.add(os.path.realpath(path))
    top = [item['path'] for item in items[:tiles]]
    wanted = {os.path.realpath(path) for path in top}
    for path in top:
        key = os.path.realpath(path)
        if key in seen:
            continue
        if len(slots) < tiles:
            slots.append(path)
        else:
            spare = [i for i, slot in enumerate(slots) if os.path.realpath(slot) not in wanted]
            if not spare:
                continue
            oldest = min(spare, key=lambda i: info.get(os.path.realpath(slots[i]), {}).get('at') or 0)
            seen.discard(os.path.realpath(slots[oldest]))
            slots[oldest] = path
        seen.add(key)
    if slots != stored and state_dir is not None:
        try:
            data.update(version=1, slots=slots)
            data.setdefault('folders', items)
            _write(state_dir, data)
        except OSError:
            pass
    placed = [(path, str(info[os.path.realpath(path)].get('by') or ''), info[os.path.realpath(path)].get('at'))
              for path in slots]
    others = [(path, who) for path, who in listing(state_dir, current)        # the test project has its own button
              if os.path.realpath(path) not in seen]
    return placed, others


def listing(state_dir, current=None, test_project=None) -> list[tuple[str, str]]:
    ""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path, who=''):
        try:
            key = os.path.realpath(path)
        except (OSError, ValueError):
            return
        if key in seen or not os.path.isdir(path):
            return
        seen.add(key)
        found.append((path, who))

    if current:
        add(str(current), '')
    for item in read(state_dir):
        add(item['path'], str(item.get('by') or ''))
    try:
        from .connections import recent_projects
        for root in recent_projects(state_dir):
            add(root)
    except Exception:  # noqa: BLE001 - the saved sessions are a bonus; the list file is enough
        pass
    if test_project:
        add(str(test_project), 'test')
    return found


def label(path, who, current=None, test_project=None) -> str:
    name = os.path.basename(str(path).rstrip('/\\')) or str(path)
    tags = []
    if test_project and os.path.realpath(path) == os.path.realpath(str(test_project)):
        name, who = 'Тестовый проект', ''
    if current and os.path.realpath(path) == os.path.realpath(str(current)):
        tags.append('сейчас')
    if who == 'host':
        tags.append('из HOST')
    return name + ' — ' + str(path) + ('  · ' + ', '.join(tags) if tags else '')
