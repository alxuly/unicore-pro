"""Metadata-only durable resource journal, not a Docker executor.

The host/daemon are trusted. External actions and inspection remain the caller's
responsibility. Unknown results never authorize replay; auth volumes are retained.
No credentials, command strings, raw daemon responses or file contents accepted.
Use owner() across an external lifecycle, not just the short per-write lock.
"""
import contextlib
import fcntl
import json
import os
import re
import stat
import uuid

HEX = re.compile(r'[a-f0-9]{64}')
ROLES = ('auth', 'controller')
PHASES = ('intent','creating','created','start_requested','running','stopping','retired','uncertain','retained')
KEYS = {'version','attempt','role','name','image','recipe','runtime','phase','identity','revision'}

class JournalError(ValueError):
    pass

def _uuid(value):
    if type(value) is not str:
        raise JournalError('invalid attempt')
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError:
        raise JournalError('invalid attempt') from None
    return value

def _hex(value):
    return type(value) is str and HEX.fullmatch(value) is not None

def resource_name(attempt, role):
    _uuid(attempt)
    if role not in ROLES:
        raise JournalError('invalid role')
    return 'unicore-auth-' + attempt + '-' + role

def validate(record):
    if type(record) is not dict or set(record) != KEYS:
        raise JournalError('record schema')
    if type(record['version']) is not int or record['version'] != 1:
        raise JournalError('record version')
    if record['name'] != resource_name(record['attempt'], record['role']):
        raise JournalError('resource name')
    if type(record['image']) is not str or not record['image'].startswith('sha256:') or not _hex(record['image'][7:]):
        raise JournalError('image identity')
    if not _hex(record['recipe']) or not _hex(record['runtime']):
        raise JournalError('recipe/runtime identity')
    if record['phase'] not in PHASES or type(record['revision']) is not int or not 0 <= record['revision'] <= 1000000:
        raise JournalError('record phase/revision')
    ident = record['identity']
    if ident is not None and not _hex(ident):
        raise JournalError('resource identity')
    if record['phase'] in ('created','start_requested','running','stopping','retired','retained') and ident is None:
        raise JournalError('missing identity')
    if record['phase'] in ('intent','creating') and ident is not None:
        raise JournalError('unexpected identity')
    if record['role'] == 'auth' and record['phase'] in ('start_requested','running','stopping','retired'):
        raise JournalError('auth volume cannot start or retire')
    if record['role'] == 'controller' and record['phase'] == 'retained':
        raise JournalError('controller cannot be retained')
    return record

def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise JournalError('duplicate JSON key')
        result[key] = value
    return result

def _reject(_):
    raise JournalError('invalid JSON constant')

def _private_file(fd):
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077 or s.st_nlink != 1:
        raise JournalError('unsafe journal file')
    return s

class Journal:
    def __init__(self, root):
        root = os.fspath(root)
        if not os.path.isabs(root) or os.path.realpath(root) != root:
            raise JournalError('canonical absolute directory required')
        self.fd = None
        parent, leaf = os.path.split(root)
        if not leaf:
            raise JournalError('dedicated journal directory required')
        parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                os.mkdir(leaf, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            self.fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            s = os.fstat(self.fd)
            if s.st_uid != os.getuid() or s.st_mode & 0o077:
                raise JournalError('private owned directory required')
            # Persist parent -> root, including a retry after uncertain fsync.
            # Fsyncing records/root alone cannot make a new root link durable.
            os.fsync(parent_fd)
        except BaseException:
            self.close()
            raise
        finally:
            os.close(parent_fd)

    def close(self):
        if getattr(self, 'fd', None) is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _base(self, attempt, role):
        return resource_name(attempt, role)

    @contextlib.contextmanager
    def _lock(self, base, suffix):
        fd = os.open(base + suffix, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            _private_file(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise JournalError('resource active or locked') from None
            yield
        finally:
            os.close(fd)

    def owner(self, attempt, role):
        return self._lock(self._base(attempt, role), '.owner')

    def read(self, attempt, role):
        base = self._base(attempt, role)
        fd = os.open(base + '.json', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self.fd)
        try:
            if _private_file(fd).st_size > 8192:
                raise JournalError('journal size limit')
            raw = os.read(fd, 8193)
            if len(raw) > 8192:
                raise JournalError('journal size limit')
            try:
                record = validate(json.loads(raw, object_pairs_hook=_pairs, parse_constant=_reject))
            except (ValueError, TypeError, UnicodeError, RecursionError):
                raise JournalError('invalid journal record') from None
            if record['attempt'] != attempt or record['role'] != role:
                raise JournalError('record identity mismatch')
            return record
        finally:
            os.close(fd)

    def _write(self, record):
        validate(record)
        raw = json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
        name = self._base(record['attempt'], record['role']) + '.json'
        temp = '.write-' + str(uuid.uuid4())
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(temp, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    def begin(self, attempt, role, *, image, recipe, runtime):
        base = self._base(attempt, role)
        record = validate(dict(version=1, attempt=attempt, role=role, name=base,
                               image=image, recipe=recipe, runtime=runtime,
                               phase='intent', identity=None, revision=0))
        with self._lock(base, '.lock'):
            try:
                os.stat(base + '.json', dir_fd=self.fd, follow_symlinks=False)
            except FileNotFoundError:
                self._write(record)
            else:
                raise JournalError('resource identity already used')
        return record

    def advance(self, attempt, role, *, expected_revision, event, identity=None, absence_verified=False):
        """Persist intent BEFORE the caller acts. Never starts/removes anything.

        identity: validated container CID, or SHA256 of independently validated
        named-volume inspect identity. Inspection is NOT implemented here.
        absence_verified only follows successful exact-name AND known-CID listing.
        """
        base = self._base(attempt, role)
        with self._lock(base, '.lock'):
            r = self.read(attempt, role)
            if type(expected_revision) is not int or r['revision'] != expected_revision:
                raise JournalError('stale journal revision')
            phase = r['phase']
            if event == 'create_requested' and phase == 'intent' and identity is None:
                r['phase'] = 'creating'
            elif event == 'identity_confirmed' and phase in ('creating','uncertain') and r['identity'] is None and _hex(identity):
                if r['identity'] is not None and r['identity'] != identity:
                    raise JournalError('resource identity changed')
                r['identity'] = identity
                r['phase'] = 'created'
            elif event == 'uncertain' and phase not in ('retired','retained') and identity is None:
                r['phase'] = 'uncertain'
            elif role == 'auth' and event == 'retain' and phase == 'created' and identity is None:
                r['phase'] = 'retained'
            elif role == 'controller' and identity is None:
                allowed = {
                    'start_requested': ('created', 'start_requested'),
                    'started': ('start_requested', 'running'),
                    'stop_requested': (('created','start_requested','running','uncertain'), 'stopping'),
                    'absence_confirmed': ('stopping', 'retired'),
                }
                transition = allowed.get(event)
                if transition is None or phase not in ((transition[0],) if type(transition[0]) is str else transition[0]):
                    raise JournalError('invalid controller transition')
                if event == 'absence_confirmed' and absence_verified is not True:
                    raise JournalError('verified absence required')
                r['phase'] = transition[1]
            else:
                raise JournalError('invalid lifecycle transition')
            r['revision'] += 1
            self._write(r)
            return r

def recovery_decision(record):
    """Advisory only; no create/start replay and never a volume delete command."""
    r = validate(record)
    if r['role'] == 'auth':
        return {'action':'retain_volume', 'identity_verified':r['identity'] is not None,
                'status':r['phase']}
    if r['phase'] == 'intent':
        return {'action':'no_external_action', 'status':'not_requested'}
    if r['phase'] == 'retired':
        return {'action':'verify_absence_again', 'status':'retired_record_only'}
    return {'action':'inspect_then_stop' if r['identity'] else 'inspect_without_replay',
            'status':'reconciliation_required'}
