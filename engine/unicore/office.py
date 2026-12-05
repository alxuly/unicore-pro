""
import json
import math
import os
import stat
from pathlib import Path
import re

from .config import ModelProfile

MAX_CONFIG = 128 * 1024
_ENV = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_ROUTE = re.compile(r'^[A-Za-z0-9_:-]{1,128}$')


class OfficeError(ValueError):
    pass


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG:
                raise OfficeError('Office configuration must be a bounded regular file')
            data = stream.read(MAX_CONFIG + 1)
        if len(data) > MAX_CONFIG:
            raise OfficeError('Office configuration exceeds size limit')
        value = json.loads(data)
        if not isinstance(value, dict):
            raise OfficeError('Office configuration must be an object')
        return value
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise OfficeError('Cannot read a valid Office configuration') from None


def _environment(values, refs=False):
    if not isinstance(values, dict) or len(values) > 32:
        raise OfficeError('Invalid Office MCP environment')
    for key, value in values.items():
        if (not isinstance(key, str) or not _ENV.fullmatch(key) or not isinstance(value, str)
                or len(value) > 8192 or '\0' in value):
            raise OfficeError('Invalid Office MCP environment entry')
        if refs and not _ENV.fullmatch(value):
            raise OfficeError('Office env_refs must contain environment variable names')
        if not refs and re.search(r'(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)', key, re.I):
            raise OfficeError('Credentials require env_refs, never literal Office environment values')
    return dict(values)


class OfficeConfig:
    def __init__(self, path, project, *, managed_contract=None):
        self.managed_contract=managed_contract
        from .managed_workspace import scope_for
        scope=scope_for(Path(project))
        if (scope is None)!=(managed_contract is None):
            raise OfficeError('Managed Office requires its explicit fresh contract')
        if managed_contract is not None:
            managed_contract.validate()
            if Path(path).absolute()!=managed_contract.office_path or Path(project).absolute()!=managed_contract.layout.project:
                raise OfficeError('Managed Office contract paths differ')
        self.path = Path(path).expanduser().resolve()
        self.project = Path(project).resolve()
        self.value = self._load()
        self.binding = managed_contract.binding if managed_contract is not None else {'office_id': self.value['office_id'], 'project': str(self.project), 'executor': 'alpha'}

    def _load(self):
        if self.managed_contract is not None:self.managed_contract.validate()
        value = self.managed_contract.read_pinned(self.path) if self.managed_contract is not None else _read(self.path)
        expected={'office_id','project','helpers','mcp'} | ({'managed'} if self.managed_contract is not None else set())
        if set(value) != expected:
            raise OfficeError('Office configuration has missing or unknown fields')
        ident = value['office_id']
        if not isinstance(ident, str) or not _ROUTE.fullmatch(ident):
            raise OfficeError('Invalid Office identity')
        root = value['project']
        if not isinstance(root, str) or not Path(root).is_absolute() or Path(root).resolve() != self.project:
            raise OfficeError('Office belongs to a different project')
        helpers = value['helpers']
        if not isinstance(helpers, dict) or len(helpers) > 16:
            raise OfficeError('Invalid Office helper allowlist')
        for route, profile in helpers.items():
            if not isinstance(route, str) or route == 'main' or not _ROUTE.fullmatch(route) or not isinstance(profile, dict):
                raise OfficeError('Invalid Office helper route')
            try:
                model = ModelProfile(**profile)
            except (TypeError, ValueError):
                raise OfficeError('Invalid Office helper profile') from None
            if model.model != route:
                raise OfficeError('Office helper model must equal its allowlisted route')
        mcp = value['mcp']
        if not isinstance(mcp, dict) or set(mcp) != {'command', 'env', 'env_refs', 'timeout'}:
            raise OfficeError('Invalid Office MCP configuration')
        cmd = mcp['command']
        if (not isinstance(cmd, list) or not 1 <= len(cmd) <= 64
                or any(not isinstance(x, str) or len(x) > 8192 or '\0' in x for x in cmd)
                or not Path(cmd[0]).is_absolute()):
            raise OfficeError('Office MCP requires an explicit absolute executable')
        _environment(mcp['env'])
        _environment(mcp['env_refs'], refs=True)
        if set(mcp['env']) & set(mcp['env_refs']):
            raise OfficeError('Office MCP literal and referenced environment names overlap')
        timeout = mcp['timeout']
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise OfficeError('Office MCP timeout must be between 0 and 300 seconds')
        return value

    def helper_profiles(self):
        current = self._load()
        if current['office_id'] != self.binding['office_id']:
            raise OfficeError('Office identity changed; restart explicitly')
        return {route: ModelProfile(**profile) for route, profile in current['helpers'].items()}


def bind_session(artifacts, office, *, resumed):
    """A sidecar contains identity only: never command/env/profile/credential values."""
    path = Path(artifacts) / 'office.json'
    if path.is_symlink():
        raise OfficeError('Office binding must not be a symlink')
    if resumed:
        existing = _read(path) if path.exists() else None
        wanted = office.binding if office is not None else None
        if existing != wanted:
            raise OfficeError('Resume Office binding differs or Office configuration is missing; start a new session')
        return
    if office is None:
        return
    write_binding(path, office.binding)


def write_binding(path, binding):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # New session only: never overwrite an existing Office identity.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(binding, stream, ensure_ascii=True)
        stream.flush()
        os.fsync(stream.fileno())
