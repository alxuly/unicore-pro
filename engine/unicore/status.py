"""Bounded, read-only metadata snapshots. Never load profiles or raw history."""
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

MAX_SESSIONS = 100
MAX_RECORDS = 10000


class StatusError(ValueError):
    pass


def metadata_tables(db):
    """Validate physical tables; never execute compatibility or arbitrary views."""
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 1:
        tables = dict(db.execute("SELECT name,type FROM sqlite_master WHERE name IN ('sessions','messages','events','v2_format','v2_sessions')"))
        if tables != {'sessions':'table','messages':'table','events':'table'}:
            raise StatusError('Invalid legacy status database schema')
        return ('sessions','messages','events')
    if version == 2:
        from .attempts import validate_schema
        from .sessions import SessionStoreError
        try:
            validate_schema(db)
        except SessionStoreError:
            raise StatusError('Invalid fenced status database schema') from None
        return ('v2_sessions','v2_messages','v2_events')
    raise StatusError('Unsupported status database version')


def snapshot(state_dir, *, project=None, session=None):
    if session is not None and not re.fullmatch(r'[0-9a-f]{32}', session):
        raise StatusError('Invalid session ID')
    path = Path(state_dir).expanduser().absolute() / 'sessions.sqlite3'
    empty = {'status': 'not_found' if session else 'empty', 'sessions': [], 'truncated': False}
    try:
        info = path.lstat()
    except FileNotFoundError:
        return empty
    except OSError:
        raise StatusError('Cannot inspect status database') from None
    if not stat.S_ISREG(info.st_mode):
        raise StatusError('Status database must be a regular non-symlink file')
    # mode=ro can create WAL shared-memory files. Do not attempt that workflow.
    if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm')):
        raise StatusError('Status unavailable for WAL databases')
    db = None
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
        now = path.lstat()
        if (info.st_dev, info.st_ino) != (now.st_dev, now.st_ino) or not stat.S_ISREG(now.st_mode):
            raise StatusError('Status database changed while opening')
        started = time.monotonic()
        ticks = [0]
        def bounded():
            ticks[0] += 1
            return ticks[0] > 200000 or time.monotonic() - started > 8
        db.set_progress_handler(bounded, 1000)
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        sessions_table, messages_table, events_table = metadata_tables(db)
        conditions, params = [], []
        if session:
            conditions.append('id=?')
            params.append(session)
        if project is not None:
            conditions.append('root=?')
            params.append(str(Path(project).expanduser().resolve()))
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        fields = ('id', 'status', 'root', 'agent', 'parent_id', 'created_at', 'updated_at')
        # Bound metadata size even in a malformed/untrusted database.
        columns = ','.join('substr(' + key + ',1,4096)' for key in fields)
        rows = db.execute('SELECT ' + columns + ' FROM ' + sessions_table + where +
                          ' ORDER BY updated_at DESC,id LIMIT ?', params + [MAX_SESSIONS + 1]).fetchall()
        result = {'status': 'ok' if rows else empty['status'], 'sessions': [], 'truncated': len(rows) > MAX_SESSIONS}
        for row in rows[:MAX_SESSIONS]:
            item = dict(zip(fields, row))
            if any(not isinstance(value, str) and not (key == 'parent_id' and value is None)
                   for key, value in item.items()):
                raise StatusError('Invalid status metadata types')
            # No body/payload ever returned to Python. Oversized JSON is not parsed.
            messages = db.execute('''SELECT CASE WHEN length(body)<=2097152 AND json_valid(body)
                THEN json_extract(body,'$.role')='tool' ELSE 0 END,
                length(body)<=2097152 AND json_valid(body)
                FROM {table} WHERE session_id=? ORDER BY seq LIMIT ?'''.format(table=messages_table),
                (item['id'], MAX_RECORDS + 1)).fetchall()
            events = db.execute('''SELECT substr(kind,1,64),
                CASE WHEN kind='context_compacted' AND length(payload)<=131072 AND json_valid(payload)
                    THEN json_extract(payload,'$.before_units') END,
                CASE WHEN kind='context_compacted' AND length(payload)<=131072 AND json_valid(payload)
                    THEN json_extract(payload,'$.after_units') END
                FROM {table} WHERE session_id=? ORDER BY seq DESC LIMIT ?'''.format(table=events_table),
                (item['id'], MAX_RECORDS + 1)).fetchall()
            partial = (len(messages) > MAX_RECORDS or len(events) > MAX_RECORDS
                       or any(entry[1] != 1 for entry in messages[:MAX_RECORDS]))
            messages, events = messages[:MAX_RECORDS], events[:MAX_RECORDS]
            compacted = [entry for entry in events if entry[0] == 'context_compacted']
            def units(value):
                return value if type(value) is int and 0 <= value <= 2**63-1 else None
            item.update(message_count=len(messages), tool_count=sum(entry[0] == 1 for entry in messages),
                        context_compacted_count=len(compacted),
                        latest_context_compacted=({'before_units': units(compacted[0][1]),
                                                   'after_units': units(compacted[0][2])} if compacted else None),
                        uncertain_count=sum(entry[0] == 'tool_uncertain' for entry in events),
                        counts_truncated=partial)
            result['sessions'].append(item)
        return result
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        if isinstance(exc, StatusError):
            raise
        raise StatusError('Cannot read status metadata safely (database unavailable, invalid, or budget exceeded)') from None
    finally:
        if db is not None:
            db.close()
