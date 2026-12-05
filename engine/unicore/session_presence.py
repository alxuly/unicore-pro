"""Which window has which session open: one session — one window.

A window holds «<sessions.sqlite3>.leases/<sid>.open» locked for as long as the session is on its screen (the
per-turn lease in sessions.py is held only while a turn runs). Opening the same session in a second window is then
refused with words (navigation_ui.navigation_refusal: «открыта в другом окне»), instead of the second window taking
it over and the first one failing its next task with «источник или политика требуют повторной проверки» (25.11).
"""
import os
from pathlib import Path

from . import platform_compat
from .sessions import SessionBusyError


def _path(state_dir, session_id):
    directory = Path(state_dir) / 'sessions.sqlite3.leases'
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / (str(session_id) + '.open')


def _open(path):
    descriptor = os.open(str(path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0), 0o600)
    if platform_compat.IS_WINDOWS and os.fstat(descriptor).st_size == 0:
        os.write(descriptor, b'0')            # msvcrt locks a byte that exists
    return descriptor


class Presence:
    """hold(): this window has the session; release() when it leaves it. Never raises for its own trouble."""

    def __init__(self):
        self.descriptor = None

    def hold(self, state_dir, session_id):
        self.release()
        if not state_dir or not session_id:
            return False
        try:
            descriptor = _open(_path(state_dir, session_id))
        except OSError:
            return False
        try:
            platform_compat.lock(descriptor, exclusive=True, blocking=False)
        except OSError:
            os.close(descriptor)
            return False
        self.descriptor = descriptor
        return True

    def release(self):
        if self.descriptor is not None:
            try:
                platform_compat.unlock(self.descriptor)
            finally:
                os.close(self.descriptor)
                self.descriptor = None


def ensure_free(state_dir, session_id):
    """Raise SessionBusyError when another window has the session open."""
    try:
        descriptor = _open(_path(state_dir, session_id))
    except OSError:
        return
    try:
        try:
            platform_compat.lock(descriptor, exclusive=True, blocking=False)
        except (BlockingIOError, PermissionError) as exc:
            raise SessionBusyError('Selected session lease is held by another owner') from exc
        except OSError as exc:
            import errno
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise SessionBusyError('Selected session lease is held by another owner') from exc
            return
        platform_compat.unlock(descriptor)
    finally:
        os.close(descriptor)
