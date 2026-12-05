"""Read-only evidence for the Office patch counts shown by the terminal."""
from . import platform_compat
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat


EMPTY_SHA = hashlib.sha256(b'').hexdigest()


@dataclass
class ChildPatch:
    token: str
    prepared: bool = False
    unknown: bool = False
    intent: str = ''
    applied: bool = False


class OfficeProgress:
    def __init__(self, runtime):
        self.runtime = Path(runtime)
        self.children = {}
        self.partial = False

    def _nonempty(self, token, recorded_path):
        # Historical child_result receipts name even empty patches. Only stat the fixed artifact
        # belonging to that child's recorded membership; never follow links or read its contents.
        expected = self.runtime / token / 'changes.patch'
        if not expected.is_absolute() or recorded_path != str(expected):
            return None
        if platform_compat.IS_WINDOWS:
            # No directory descriptors: check the same path by name; reparse points (junctions) are refused.
            try:
                for ancestor in reversed(expected.parents):
                    if (ancestor == self.runtime or self.runtime in ancestor.parents) and platform_compat.is_link_like(ancestor):
                        return None
                info = os.stat(expected, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not platform_compat.is_link_like(expected):
                    return info.st_size > 0
            except OSError:
                pass
            return None
        flags = os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW
        fd = os.open('/', flags)
        try:
            for depth, name in enumerate(expected.parts[1:-1], start=1):
                next_fd = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                if depth >= len(self.runtime.parts) - 1:
                    owner = os.fstat(fd)
                    if owner.st_uid != platform_compat.getuid() or owner.st_mode & 0o022:
                        return None
            info = os.stat('changes.patch', dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == platform_compat.getuid() and not info.st_mode & 0o022:
                return info.st_size > 0
        except OSError:
            pass
        finally:
            os.close(fd)
        return None

    def observe(self, kind, payload):
        child = payload.get('session_id')
        if not isinstance(child, str) or not re.fullmatch('[0-9a-f]{32}', child):
            return
        if kind == 'ultra.child_created':
            if payload.get('role') in ('explore', 'verify'):
                return                    # read-only executors never produce a patch (ultra_workflow.py)
            token = payload.get('token')
            if isinstance(token, str) and re.fullmatch('[0-9a-f]{32}', token):
                if child not in self.children and len(self.children) >= 256:
                    self.children.pop(next(iter(self.children)))
                    self.partial = True
                self.children.setdefault(child, ChildPatch(token))
            return
        row = self.children.get(child)
        if row is None:
            return
        if kind == 'ultra.child_result' and payload.get('status') == 'completed':
            nonempty = self._nonempty(row.token, payload.get('patch'))
            row.prepared = nonempty is True
            row.unknown = nonempty is None
            return
        digest = payload.get('sha256')
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            return
        if kind == 'ultra.child_inspected':
            row.prepared = digest != EMPTY_SHA
            row.unknown = False
        elif kind == 'ultra.integration_intent':
            row.intent = digest
        elif kind == 'ultra.integration_complete':
            if row.intent and row.intent != digest:
                return
            row.intent = ''
            row.applied = digest != EMPTY_SHA
            row.unknown = False

    def label(self):
        if not self.children:
            return 'Патчи: сведения недоступны' if self.partial else ''
        rows = self.children.values()
        prepared = sum(row.prepared or row.applied for row in rows)
        applied = sum(row.applied for row in rows)
        parts = [f'Патчи: подготовлено {prepared}', f'применено {applied}']
        uncertain = sum(bool(row.intent) for row in rows)
        unknown = sum(row.unknown for row in rows)
        if uncertain:
            parts.append(f'без подтверждения {uncertain}')
        if unknown:
            parts.append(f'данных недостаточно {unknown}')
        if self.partial:
            parts.append('часть истории')
        return ' · '.join(parts)
