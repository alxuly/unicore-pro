"""/settings — knobs the person can change without editing the model profile (29.11, screenshot: «Ответ упёрся в
лимит max_output. Увеличьте max_output в профиле» — and nowhere to do it).

Stored in <state>/settings.json, read by every way of starting (the state is shared). They tune requests, never the
profile itself: a saved session keeps its profile and fingerprint, so changing a limit never blocks /resume.

max_output   tokens one answer may take (None: the profile's); reasoning models spend part of it thinking
auto_raise   when an answer hits that limit: raise it (doubling, up to output_cap) and send the message again
output_cap   the most auto_raise goes to
timeout      seconds a model may stay silent (None: the profile's)
theme_fx     motion in the interface (the shimmering [unicore], the spinner)
memory_anchor  repeat the memory next to the latest message in a long conversation
font         the terminal's font the interface marks are drawn for (/fonts; 'auto': guessed from the terminal)
mouse        the interface takes the mouse (wheel, clicks, drag-select-copy); off — the terminal's own selection
adapt        Адаптивность: the reply's wording follows the person's ('off', 'light', 'full'; tone.py)
rage         /rage: everything the model can give (rage.py)
typeface     italic: 'soul' (thoughts and quotes only), 'strict' (none), 'expressive' (as before)
retry        a model that does not answer: 'patient' (15 с, 30 с, 1, 5, 10, 30 мин from the failure), 'quick'
             (2–30 s, a few tries), 'off' (no repeat) — provider.retry_delay
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

NAME = 'settings.json'
DEFAULTS = {'max_output': None, 'auto_raise': True, 'output_cap': 32768, 'timeout': None,
            'theme_fx': True, 'memory_anchor': True, 'font': 'auto', 'typeface': 'soul', 'rage': False, 'extreme': False, 'secure': False, 'secure_pro': False, 'local_power': 'normal', 'temperature': 'model', 'adapt': 'light', 'mouse': True, 'retry': 'patient', 'accent': None, 'think': None}
CHOICES = {'font': ('auto', 'plex', 'jetbrains', 'cascadia', 'fira', 'geist', 'menlo', 'consolas', 'dejavu', 'safe'),
           'typeface': ('soul', 'strict', 'expressive'), 'adapt': ('off', 'light', 'full'), 'retry': ('patient', 'quick', 'off'),
           'local_power': ('normal', 'max')}
LIMITS = {'max_output': (256, 262144), 'output_cap': (1024, 262144), 'timeout': (10, 3600)}

_lock = threading.Lock()
_state: dict = {'path': None, 'values': dict(DEFAULTS)}


def _clean(values: dict) -> dict:
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = values.get(key, default)
        if key in LIMITS:
            low, high = LIMITS[key]
            if value is None or (type(value) is int and low <= value <= high) or \
                    (key == 'timeout' and isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high):
                out[key] = value
        elif isinstance(default, bool) and isinstance(value, bool):
            out[key] = value
        elif key in CHOICES and value in CHOICES[key]:
            out[key] = value
        elif key == 'temperature' and (value in ('model', 'auto') or (isinstance(value, (int, float)) and not isinstance(value, bool)
                                                                    and 0 <= value <= 2)):
            out[key] = value
        elif key == 'think' and (value is None or value in ('off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')):
            out[key] = value
        elif key == 'accent' and (value is None or (isinstance(value, str) and len(value) < 16 and len(value.split(';')) == 3
                                                    and all(part.isdigit() and int(part) < 256 for part in value.split(';')))):
            out[key] = value
    return out


def load(state_dir) -> dict:
    """Read <state>/settings.json once at start (a broken file means the defaults)."""
    path = Path(state_dir) / NAME if state_dir is not None else None
    values = {}
    if path is not None:
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size < 65536:
                values = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            values = {}
    with _lock:
        _state['path'] = path
        _state['values'] = _clean(values if isinstance(values, dict) else {})
        if not _state['values']['theme_fx']:
            os.environ['UNICORE_THEME_FX'] = '0'
        return dict(_state['values'])


def get(key):
    with _lock:
        return _state['values'].get(key, DEFAULTS.get(key))


def values() -> dict:
    with _lock:
        return dict(_state['values'])


def set_value(key, value) -> None:
    if key not in DEFAULTS:
        raise ValueError('unknown setting: ' + str(key))
    with _lock:
        candidate = dict(_state['values'], **{key: value})
        cleaned = _clean(candidate)
        if cleaned[key] != value:
            low, high = LIMITS.get(key, (None, None))
            raise ValueError('Допустимо: %s–%s или «из профиля».' % (low, high) if low else 'Недопустимое значение.')
        _state['values'] = cleaned
        if key == 'theme_fx':
            os.environ['UNICORE_THEME_FX'] = '1' if value else '0'
        path = _state['path']
        if path is None:
            return
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name(NAME + '.%d.tmp' % os.getpid())
        temporary.write_text(json.dumps(cleaned, ensure_ascii=False, indent=1), encoding='utf-8')
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)


# limit and saved it for good — above every later profile. Now: a thinking model on one's own server gets room from
# the start (OUTPUT_FLOOR, the request then fits it into what the window leaves); a raise after a cut lives until the
# process ends; a saved max_output below the floor (most likely an old raise) no longer holds a local model down.
OUTPUT_FLOOR = 32768
_session = {'raised': 0}
CLOUD_HOSTS = ('api.openai.com', 'api.anthropic.com', 'openrouter.ai', 'api.groq.com', 'api.together.xyz',
               'api.deepseek.com', 'integrate.api.nvidia.com', 'api.mistral.ai', 'generativelanguage.googleapis.com',
               'api.fireworks.ai', 'api.x.ai', 'api.cerebras.ai', 'api.moonshot.ai', 'dashscope.aliyuncs.com')


def cloud(base_url) -> bool:
    """A hosted API with its own output caps (a limit above them is refused), not one's own server."""
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(str(base_url or '')).hostname or '').lower()
    except ValueError:
        return False
    return any(host == item or host.endswith('.' + item) for item in CLOUD_HOSTS)


def raise_for_session(value: int) -> None:
    _session['raised'] = max(_session['raised'], int(value))


def output_limit(profile_value, base_url=None) -> int:
    """The max_output a request asks for (the request then keeps it inside what the context window leaves):
    the person's own /settings value, else the larger of the profile's and this session's raise — and on one's own
    server never below OUTPUT_FLOOR."""
    own = get('max_output')
    profile = int(profile_value or 4096)
    hosted = cloud(base_url) if base_url is not None else False
    if own and (hosted or int(own) >= OUTPUT_FLOOR):
        return max(int(own), _session['raised'])
    value = max(profile, _session['raised'])
    return value if hosted else max(value, OUTPUT_FLOOR)


def request_timeout(profile_value) -> float:
    own = get('timeout')
    return float(own) if own else float(profile_value or 60.0)


def raised_limit(current: int) -> int | None:
    """The next max_output after an answer was cut off, or None when auto_raise is off or the cap is reached."""
    if not get('auto_raise'):
        return None
    cap = int(get('output_cap') or 32768)
    if current >= cap:
        return None
    return min(cap, max(current * 2, 8192))
