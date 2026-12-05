"""Local editor binding, not Office execution/resume authorization.

Issued only after the normal CLI fresh/resume path, immediately before TUI.
No router, provider, worker, credential or history recovery operations.
"""
from . import platform_compat
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat

LIMIT = 131072
ERROR = 'Office draft binding unavailable'


def _pairs(items):
    out = {}
    for key, value in items:
        if key in out:
            raise ValueError(ERROR)
        out[key] = value
    return out


def _json(raw):
    if not isinstance(raw, (bytes, str)) or len(raw) > LIMIT:
        raise ValueError(ERROR)
    try:
        return json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise ValueError(ERROR) from None


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    except (ValueError, RecursionError, TypeError):
        raise ValueError(ERROR) from None


@dataclass(frozen=True, eq=False)
class OfficeDraftBinding:
    """Immutable local fingerprint; cannot start or resume an Office worker."""
    store: object
    contract: object
    session_id: str
    project: str
    db_identity: tuple
    seal: str
    profile: str
    runtime: str

    @property
    def key(self):
        # Stable on eligible resume: no PID, callback or newly issued nonce.
        return hashlib.sha256(self.seal.encode()).hexdigest()

    def check(self, store, session_id, project):
        from .managed_workspace import validate_managed_session
        from .managed_office import _read, _resume_runtime
        contract = self.contract
        layout = contract.layout
        if (store is not self.store or session_id != self.session_id or project != self.project
                or contract.session_id != session_id or _canonical(contract.binding) != self.seal
                or not store.private_files or Path(store.path).absolute() != layout.state / 'sessions.sqlite3'
                or self.project != str(layout.project) or store._opened_identity != self.db_identity):
            raise ValueError(ERROR)
        validate_managed_session(layout, layout.project, layout.state)
        info = os.stat(store.path, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != platform_compat.getuid()
                or (info.st_dev, info.st_ino) != self.db_identity):
            raise ValueError(ERROR)
        if contract.directory != layout.state / 'fresh-office' / contract.nonce:
            raise ValueError(ERROR)
        # Existing immutable launch files only. Never contract.validate(): it makes HTTP requests.
        for path, digest in contract.file_hashes:
            raw, _ = _read(layout, Path(path))
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(ERROR)
        raw, _ = _read(layout, contract.directory / 'claim.json')
        if _canonical(_json(raw)) != _canonical({'session_id': session_id, 'binding': contract.binding}):
            raise ValueError(ERROR)
        if _resume_runtime() != self.runtime:
            raise ValueError(ERROR)
        expected = {
            'managed.scope': {'scope': 'managed_content_copy_only', 'namespace_id': layout.namespace_id,
                              'registry_sha256': layout.registry_sha256, 'project': project},
            'managed.office_claim': contract.binding,
            'managed.office_runtime': {'schema_version': 1, 'runtime': self.runtime},
        }
        # CASE bounds hydration before JSON parsing; LIMIT detects duplicate receipts.
        with store._lock:
            row = store._db.execute('SELECT CASE WHEN length(CAST(root AS BLOB))<=4096 THEN root END AS root,parent_id,CASE WHEN length(CAST(agent AS BLOB))<=128 THEN agent END AS agent,CASE WHEN length(CAST(profile AS BLOB))<=? THEN profile END AS profile FROM v2_sessions WHERE id=?', (LIMIT, session_id)).fetchone()
            if (row is None or row['root'] != project or row['parent_id'] is not None
                    or row['agent'] != '[unicore] Office ' + contract.nonce
                    or _canonical(_json(row['profile'])) != self.profile):
                raise ValueError(ERROR)
            for kind, value in expected.items():
                rows = store._db.execute('SELECT CASE WHEN length(CAST(payload AS BLOB))<=? THEN payload END AS payload FROM v2_events WHERE session_id=? AND kind=? LIMIT 2', (LIMIT, session_id, kind)).fetchall()
                if len(rows) != 1 or _canonical(_json(rows[0]['payload'])) != _canonical(value):
                    raise ValueError(ERROR)
        layout.validate()


def issue_office_draft_binding(store, session_id, project, contract):
    """Called by authenticated interactive setup, never substitutes for that setup."""
    from dataclasses import asdict
    from .managed_office import ManagedOfficeContract, _resume_runtime
    from .managed_workspace import ManagedLayout
    if type(contract) is not ManagedOfficeContract or type(contract.layout) is not ManagedLayout:
        raise ValueError(ERROR)
    identity = getattr(store, '_opened_identity', None)
    if type(identity) is not tuple or len(identity) != 2:
        raise ValueError(ERROR)
    result = OfficeDraftBinding(store, contract, session_id, project, identity,
                                _canonical(contract.binding), _canonical(asdict(contract.profile)), _resume_runtime())
    result.check(store, session_id, project)
    return result
