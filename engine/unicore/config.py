"""Explicit, credential-free configuration for a Chat Completions endpoint."""
from dataclasses import asdict, dataclass
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit


def is_loopback(host):
    """Recognize loopback literals without DNS or service discovery."""
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ModelProfile:
    model: str
    base_url: str
    api_key_env: str = ''
    context_window: int = 32768
    max_output: int = 4096
    slots: int = 1
    timeout: float = 60.0
    stream_usage: bool = True

    def __post_init__(self):
        if type(self.stream_usage) is not bool:
            raise ValueError('stream_usage must be a boolean')
        if not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 512 or any(ord(c) < 32 for c in self.model):
            raise ValueError('Model ID must be a nonempty string of at most 512 characters')
        if not isinstance(self.base_url, str) or not self.base_url or any(c.isspace() or ord(c) < 32 for c in self.base_url) or '\\' in self.base_url:
            raise ValueError('Endpoint must be an HTTP or HTTPS base URL')
        try:
            parts = urlsplit(self.base_url)
            port = parts.port
            host = parts.hostname
        except ValueError:
            raise ValueError('Endpoint URL is invalid') from None
        if parts.scheme not in ('http', 'https') or not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
            raise ValueError('Endpoint must be HTTP(S) without credentials, query or fragment')
        if port is not None and not 1 <= port <= 65535:
            raise ValueError('Endpoint port is invalid')
        if not isinstance(self.api_key_env, str) or (self.api_key_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', self.api_key_env)):
            raise ValueError('API key reference must be an environment variable name')
        if self.api_key_env and parts.scheme == 'http' and not is_loopback(host):
            raise ValueError('Credentials require HTTPS for a nonloopback endpoint')
        for name in ('context_window', 'max_output', 'slots'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(name + ' must be a positive integer')
        if self.max_output > self.context_window:
            raise ValueError('max_output must not exceed context_window')
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError('timeout must be a positive finite number')


# Interface settings a person may keep in profile.json. They are not part of the endpoint identity:
# changing them neither blocks resume nor changes profile fingerprints (compact_settings.py reads them;
# "vision": true|false — whether the model takes images — is read by images.py; models: model_router.py).
INTERFACE_FIELDS = ('compact_at', 'compact_keep_turns', 'models', 'vision')


def model_fields(values):
    return {key: value for key, value in values.items() if key not in INTERFACE_FIELDS}


def load_profile(path: Path):
    """Load only the requested file; never discover provider keys or profiles."""
    path = Path(path)
    try:
        with path.open('rb') as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError('Profile is too large')
        values = json.loads(data.decode('utf-8'))
        if not isinstance(values, dict):
            raise ValueError('Profile must be a JSON object')
        return ModelProfile(**model_fields(values))
    except (UnicodeError, json.JSONDecodeError, TypeError):
        raise ValueError('Profile has an invalid format or unknown fields') from None


def save_profile(path: Path, profile):
    """Atomically persist a private profile containing an env name, never a key."""
    if not isinstance(profile, ModelProfile):
        raise ValueError('Expected a ModelProfile')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=str(path.parent))
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(asdict(profile), stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)
