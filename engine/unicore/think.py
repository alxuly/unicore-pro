""
import json
import re
import threading
import time

WORDS = ('off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
NAMES = {'off': 'без размышлений', 'none': 'без размышлений', 'minimal': 'минимум', 'low': 'мало', 'medium': 'средне',
         'high': 'много', 'xhigh': 'очень много', 'max': 'максимум'}
_cache = {}
_lock = threading.Lock()


def _root(base_url):
    from urllib.parse import urlsplit
    from .config import is_loopback
    try:
        parts = urlsplit(str(base_url or ''))
    except ValueError:
        return None
    if not is_loopback(parts.hostname or ''):
        return None
    return '%s://%s' % (parts.scheme or 'http', parts.netloc)


def levels(base_url):
    """The levels the server's chat template names, in WORDS order; () when unknown or not one's own server."""
    root = _root(base_url)
    if root is None:
        return ()
    with _lock:
        cached = _cache.get(root)
        if cached is not None and time.monotonic() - cached[1] < 300:
            return cached[0]
    found = ()
    try:
        from urllib.request import ProxyHandler, Request, build_opener
        with build_opener(ProxyHandler({})).open(Request(root + '/props'), timeout=2.0) as response:
            data = json.loads(response.read(4_000_000).decode('utf-8'))
        template = str(data.get('chat_template') or '') if isinstance(data, dict) else ''
        if 'reasoning_effort' in template:
            named = set(re.findall(r'["\'](' + '|'.join(WORDS) + r')["\']', template))
            found = tuple(word for word in WORDS if word in named)
            if 'enable_thinking' in template and 'off' not in found:
                found = ('off',) + found
    except Exception:  # noqa: BLE001 - not llama.cpp, not up yet: nothing is sent
        found = ()
    with _lock:
        _cache[root] = (found, time.monotonic())
    return found


def setting():
    from . import runtime_settings
    value = runtime_settings.get('think')
    return value if value in WORDS else None


def kwargs(base_url, side=False):
    """chat_template_kwargs for this request, or None (the server's own level)."""
    have = levels(base_url)
    if not have:
        return None
    if side:
        light = next((word for word in ('low', 'minimal') if word in have), None)
        chosen = light
    else:
        chosen = setting()
    if chosen is None or chosen not in have:
        return None
    if chosen in ('off', 'none'):
        return {'enable_thinking': False, 'reasoning_effort': chosen}
    return {'reasoning_effort': chosen}


def command(tui, argument):
    """/think [off|low|high|xhigh|server]."""
    from . import runtime_settings
    profile = getattr(getattr(getattr(tui, 'agent', None), 'provider', None), 'profile', None)
    base = getattr(profile, 'base_url', '')
    have = levels(base)
    word = (argument or '').strip().lower()
    current = setting()
    if not word:
        if not have:
            tui.notice('/think работает со своим сервером llama.cpp, чей шаблон знает уровни размышлений; у этой модели их '
                       'не видно — уровень решает сервер.')
        else:
            tui.notice('Размышления: %s. Доступно: %s. /think server — как настроен сервер.' % (
                (current + ' · ' + NAMES.get(current, '')) if current else 'как на сервере', ', '.join(have)))
        return True
    if word in ('server', 'сервер', 'default', 'auto'):
        runtime_settings.set_value('think', None)
        tui.notice('Размышления: как настроен сервер.')
        return True
    if word not in WORDS:
        tui.notice('Уровень: ' + (', '.join(have) if have else 'off, low, high, xhigh') + ' или server.')
        return False
    if have and word not in have:
        tui.notice('Шаблон этой модели не знает уровень «%s» (сервер ответил бы ошибкой). Есть: %s.' % (word, ', '.join(have)))
        return False
    runtime_settings.set_value('think', word)
    tui.notice('Размышления: %s · %s.' % (word, NAMES.get(word, '')) + ('' if have else ' Сработает на своём сервере llama.cpp.'))
    return True
