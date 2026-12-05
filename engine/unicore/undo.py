"""/undo for the main agent's file edits in the full-screen interface.

Scope, on purpose narrow:
- only edit_file / multi_edit / write_file of the main agent through the plain local ToolExecutor;
- kept per session in the private state folder (state/undo/<session>.json, owner-only), so /undo and /rewind
  survive a restart; the session journal next to it already holds the same texts as tool arguments;
- a file is restored only if it still holds exactly what the agent wrote; anything changed since is skipped;
- commands (run_command) and executors' work are never undone.
"""
import json
import os
import stat
import tempfile

from . import platform_compat

MAX_TURNS = 50
MAX_BYTES = 16 * 1024 * 1024      # the file on disk; the oldest turns go first


class UndoLog:
    def __init__(self, core, path=None):
        self.core = core
        self.turns = []          # lists of (path, text before, text written), one per turn
        self.indexes = []        # the session message index where each turn's request starts (None if unknown)
        self._pending = {}
        self.undone = []         # turns taken back by /undo, newest last: /redo puts them back (this run only)
        self.path = path
        self._load()

    def _load(self):
        if self.path is None:
            return
        try:
            value = json.loads(open(self.path, encoding='utf-8').read())
            for turn in value.get('turns', []):
                changes = [tuple(item) for item in turn.get('changes', [])
                           if isinstance(item, list) and len(item) == 3 and isinstance(item[0], str)
                           and (item[1] is None or isinstance(item[1], str)) and isinstance(item[2], str)]
                index = turn.get('index')
                self.turns.append(changes)
                self.indexes.append(index if isinstance(index, int) and not isinstance(index, bool) else None)
        except (OSError, ValueError, AttributeError, TypeError):
            self.turns, self.indexes = [], []

    def _save(self):
        if self.path is None:
            return
        turns = [{'index': index, 'changes': [list(item) for item in changes]}
                 for index, changes in zip(self.indexes, self.turns) if changes]
        data = json.dumps({'version': 1, 'turns': turns}, ensure_ascii=False)
        while len(data.encode('utf-8')) > MAX_BYTES and turns:
            turns.pop(0)
            data = json.dumps({'version': 1, 'turns': turns}, ensure_ascii=False)
        try:
            folder = os.path.dirname(self.path)
            os.makedirs(folder, mode=0o700, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix='.undo-', dir=folder)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                stream.write(data)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except OSError:
            pass                 # undo still works for this run; only the copy for a restart is missing

    def branch(self, path, before_index):
        """For a conversation rewound into a new session: its edit log is this one's turns that started before
        the cut, so /undo and /rewind keep working there."""
        other = UndoLog(self.core, None)
        for index, changes in zip(self.indexes, self.turns):
            if changes and index is not None and index < before_index:
                other.turns.append(list(changes))
                other.indexes.append(index)
        other.path = path
        other._save()

    def begin_turn(self, index=None):
        if not self.turns or self.turns[-1]:
            self.turns.append([])
            self.indexes.append(index)
        else:
            self.indexes[-1] = index
        del self.turns[:-MAX_TURNS]
        del self.indexes[:-MAX_TURNS]
        self._pending.clear()

    def _text(self, relative):
        """Current text, or None when the path does not exist. Raises for anything not safely readable."""
        if not os.path.lexists(str(self.core.root / relative)):
            return None
        return self.core._read(self.core._path(relative))

    def before(self, call_id, name, arguments):
        if name not in ('edit_file', 'multi_edit', 'write_file') or not isinstance(arguments, dict) or not isinstance(call_id, str):
            return
        relative = arguments.get('path')
        if not isinstance(relative, str):
            return
        try:
            self._pending[call_id] = (relative, self._text(relative))
        except Exception:  # noqa: BLE001 - unreadable before the change: this step is simply not undoable
            self._pending.pop(call_id, None)

    def after(self, call_id, result):
        item = self._pending.pop(call_id, None)
        if item is None or not self.turns:
            return
        relative, previous = item
        try:
            if json.loads(result).get('ok') is not True:
                return
            current = self._text(relative)
        except Exception:  # noqa: BLE001
            return
        if current is None or current == previous:
            return
        self.undone = []         # a new edit after /undo: the undone ones can no longer be redone safely
        self.turns[-1].append((relative, previous, current))
        self._save()

    def last(self):
        """Changes of the most recent turn that changed files, oldest first; [] when there is nothing."""
        for turn in reversed(self.turns):
            if turn:
                return list(turn)
        return []

    def paths(self):
        seen = []
        for relative, _, _ in self.last():
            if relative not in seen:
                seen.append(relative)
        return seen

    def _delete(self, relative, expected):
        path = self.core._path(relative)
        with self.core._parent(path) as fd:
            name = path.name if fd is not None else str(path)
            handle = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0), dir_fd=fd)
            with os.fdopen(handle, 'rb') as current:
                info = os.fstat(current.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or current.read(len(expected) + 1) != expected:
                    raise ValueError('changed')
                latest = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (latest.st_dev, latest.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError('changed')
                if not platform_compat.IS_WINDOWS:
                    os.unlink(name, dir_fd=fd)
            if platform_compat.IS_WINDOWS:
                os.unlink(name)   # Windows cannot delete a file that is still open

    def paths_since(self, message_index):
        """Files changed by the turns that started at or after a session message index."""
        seen = []
        for index, changes in zip(self.indexes, self.turns):
            if index is not None and index >= message_index:
                for relative, _, _ in changes:
                    if relative not in seen:
                        seen.append(relative)
        return seen

    def undo_since(self, message_index):
        """Restore every turn that started at or after a message index, newest first."""
        restored, skipped = [], []
        while True:
            position = next((i for i in range(len(self.turns) - 1, -1, -1)
                             if self.turns[i] and self.indexes[i] is not None and self.indexes[i] >= message_index), None)
            if position is None:
                break
            done, missed = self._undo_turn(position)
            restored += [path for path in done if path not in restored]
            skipped += missed
        return restored, skipped

    def undo_last(self):
        """Restore the most recent turn's files. Returns (restored paths, [(path, reason)])."""
        index = next((i for i in range(len(self.turns) - 1, -1, -1) if self.turns[i]), None)
        if index is None:
            return [], []
        changes, where = list(self.turns[index]), self.indexes[index]
        restored, skipped = self._undo_turn(index)
        if restored and not skipped:
            self.undone.append((changes, where))      # only a clean undo can be redone exactly
        return restored, skipped

    def redo_last(self):
        """/redo: put back the changes of the turn /undo took back last, when every file still holds what /undo left
        there. Returns (restored paths, [(path, reason)])."""
        if not self.undone:
            return [], []
        changes, where = self.undone[-1]
        for relative, previous, _written in changes:
            try:
                if self._text(relative) != previous:
                    return [], [(relative, 'изменён после /undo; вернуть правки нельзя, ничего не тронуто')]
            except Exception:  # noqa: BLE001
                return [], [(relative, 'недоступен; ничего не тронуто')]
        self.undone.pop()
        restored, skipped, done = [], [], []
        for relative, previous, written in changes:
            try:
                if previous is None:
                    self._create(relative, written.encode('utf-8'))
                else:
                    self.core._replace_content(self.core._path(relative), previous, written.encode('utf-8'))
                done.append((relative, previous, written))
                if relative not in restored:
                    restored.append(relative)
            except Exception:  # noqa: BLE001 - never guess
                skipped.append((relative, 'не удалось записать; проверьте файл'))
                break
        if done:
            self.turns.append(done)
            self.indexes.append(where)
            self._save()
        return restored, skipped

    def _create(self, relative, data):
        path = self.core._path(relative)
        if not path.parent.is_dir():
            self.core._make_parents(path)
        with self.core._parent(path) as fd:
            handle = os.open(path.name if fd is not None else str(path),
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY,
                             0o600, dir_fd=fd)
            with os.fdopen(handle, 'wb') as stream:
                stream.write(data)

    def _undo_turn(self, index):
        changes = self.turns.pop(index)
        self.indexes.pop(index)
        restored, skipped, blocked = [], [], set()
        for relative, previous, written in reversed(changes):
            if relative in blocked:
                continue
            try:
                current = self._text(relative)
                if current != written:
                    raise ValueError('changed')
                if previous is None:
                    self._delete(relative, written.encode('utf-8'))
                else:
                    self.core._replace_content(self.core._path(relative), written, previous.encode('utf-8'))
                if relative not in restored:
                    restored.append(relative)
            except Exception:  # noqa: BLE001 - never guess: leave the file exactly as it is
                blocked.add(relative)
                partly = relative in restored
                if partly:
                    restored.remove(relative)
                skipped.append((relative, 'возвращён не полностью: проверьте файл' if partly
                                else 'изменён после правки агента или недоступен; не тронут'))
        self._save()
        return restored, skipped
