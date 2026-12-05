"""One sqlite3 connection shared by threads, used by one thread at a time.

The stores open their connection with check_same_thread=False and guard their own methods with a lock, but
a few readers elsewhere (goals, attempts, the status line) use ``store._db`` directly. Python's sqlite3 module
is not safe when two threads use the same connection at once: its statement cache can be freed under the other
thread, which corrupts memory (on Windows: «'range_iterator' object is not subscriptable» far away, or the
process ends with 0xC0000005). Every call on the connection and on its cursors now takes the owner's lock.
"""
import threading


class LockedCursor:
    __slots__ = ('_cursor', '_lock')

    def __init__(self, cursor, lock):
        object.__setattr__(self, '_cursor', cursor)
        object.__setattr__(self, '_lock', lock)

    def fetchone(self):
        with self._lock:
            return self._cursor.fetchone()

    def fetchall(self):
        with self._lock:
            return self._cursor.fetchall()

    def fetchmany(self, *args):
        with self._lock:
            return self._cursor.fetchmany(*args)

    def __iter__(self):
        with self._lock:
            rows = self._cursor.fetchall()
        return iter(rows)

    def execute(self, *args):
        with self._lock:
            self._cursor.execute(*args)
        return self

    def executemany(self, *args):
        with self._lock:
            self._cursor.executemany(*args)
        return self

    def close(self):
        with self._lock:
            self._cursor.close()

    def __getattr__(self, name):          # rowcount, lastrowid, description …
        return getattr(self._cursor, name)

    def __setattr__(self, name, value):
        setattr(self._cursor, name, value)


class LockedConnection:
    __slots__ = ('_conn', '_owner', '_own', '_held')

    def __init__(self, conn, owner=None, lock=None):
        object.__setattr__(self, '_conn', conn)
        object.__setattr__(self, '_owner', owner)
        object.__setattr__(self, '_own', lock or threading.RLock())
        object.__setattr__(self, '_held', threading.local())     # the lock each `with` took, per thread

    @property
    def _lock(self):
        lock = getattr(self._owner, '_lock', None) if self._owner is not None else None
        if lock is None:
            lock = getattr(self._owner, 'lock', None) if self._owner is not None else None
        return lock if lock is not None else self._own

    def execute(self, *args):
        lock = self._lock
        with lock:
            return LockedCursor(self._conn.execute(*args), lock)

    def executemany(self, *args):
        lock = self._lock
        with lock:
            return LockedCursor(self._conn.executemany(*args), lock)

    def executescript(self, *args):
        lock = self._lock
        with lock:
            return LockedCursor(self._conn.executescript(*args), lock)

    def cursor(self, *args):
        lock = self._lock
        with lock:
            return LockedCursor(self._conn.cursor(*args), lock)

    def commit(self):
        with self._lock:
            return self._conn.commit()

    def rollback(self):
        with self._lock:
            return self._conn.rollback()

    def close(self):
        with self._lock:
            return self._conn.close()

    def __enter__(self):
        lock = self._lock
        lock.acquire()
        try:
            self._conn.__enter__()
        except BaseException:
            lock.release()
            raise
        stack = getattr(self._held, 'stack', None)
        if stack is None:
            stack = self._held.stack = []
        stack.append(lock)
        return self

    def __exit__(self, *exc):
        lock = self._held.stack.pop()
        try:
            return self._conn.__exit__(*exc)
        finally:
            lock.release()

    def __getattr__(self, name):          # row_factory, in_transaction, total_changes …
        return getattr(self._conn, name)

    def __setattr__(self, name, value):
        setattr(self._conn, name, value)


def locked(conn, owner=None):
    return LockedConnection(conn, owner)
