"""The real context window of a model: what its server reports, what is known about it, and what it refused.

A profile states a window, but servers often serve less than the model's paper size (a free hosted endpoint
may cap a 1M model at 128k) and an OpenAI-compatible `/models` list rarely says anything. Three sources, in
order of trust:
  1. a server's refusal ("maximum context length is 131072 tokens") — remembered per endpoint and model in
     the state folder, and from then on the budget never assumes more;
  2. the `/models` listing, when a server includes a length (vLLM, SGLang, OpenRouter, LM Studio, llama.cpp);
  3. a small table of well-known model families.
And above them all the person's own choice — `/window 512k` — kept per endpoint and model in the same file.
It replaces the profile's window without changing the profile (sessions stay resumable); a later refusal of
the server still lowers it.
"""
import json
import os
import re
import tempfile
import time
from pathlib import Path

FILE_NAME = 'model-windows.json'
MIN_WINDOW = 1024

_REFUSALS = (
    r"maximum context length is\s*([\d,_ ]+)\s*tokens",
    r"max(?:imum)?[_ ]model[_ ]len(?:gth)?\D{0,12}([\d,_]+)",
    r"context (?:length|window|size)(?: limit)?(?: of| is|:)?\s*([\d,_]+)\s*tokens",
    r"exceeds? (?:the )?(?:model'?s? )?(?:maximum )?context (?:length|window)(?: limit)?(?: of)?\s*([\d,_]+)",
    r"(?:prompt|input) is too long[^\d]{0,60}maximum[^\d]{0,20}([\d,_]+)",
    r"n_ctx(?:_slot)?\s*[=:]\s*([\d,_]+)",
    r"tokens?\s*>\s*([\d,_]+)\s*maximum",
)

# (prefix of the model id after any "vendor/" part, window). Paper sizes from the model makers' pages.
KNOWN = (
    ('gpt-6', 1050000), ('gpt-5', 400000), ('gpt-4.1', 1047576), ('gpt-4o', 128000),
    ('o3', 200000), ('o4-mini', 200000), ('claude-', 200000),
    ('glm-5.3', 1048576), ('kimi-k3', 1048576), ('nemotron-3.5', 1048576), ('mistral-large-4', 1000000),
)
_LISTING_KEYS = ('context_length', 'context_window', 'max_model_len', 'max_context_length', 'max_input_tokens',
                 'context_size', 'loaded_context_length', 'n_ctx')


def limit_from_error(text):
    """The window a server's refusal names, or None."""
    text = str(text or '')
    for pattern in _REFUSALS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            digits = re.sub(r'\D', '', match.group(1))
            if digits and MIN_WINDOW <= int(digits) <= 100_000_000:
                return int(digits)
    return None


def from_listing(item):
    """The window a `/models` entry reports, or None."""
    if not isinstance(item, dict):
        return None
    places = [item, item.get('top_provider'), item.get('meta'), item.get('metadata'), item.get('capabilities')]
    for place in places:
        if not isinstance(place, dict):
            continue
        for key in _LISTING_KEYS + ('n_ctx_train',):
            value = place.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and MIN_WINDOW <= value <= 100_000_000:
                return value
    return None


def known_window(model):
    name = str(model or '').casefold().rsplit('/', 1)[-1]
    for prefix, window in KNOWN:
        if name.startswith(prefix):
            return window
    return None


def _key(base_url, model):
    return (str(base_url or '').rstrip('/') + ' ' + str(model or '')).strip()


def _path(state_dir):
    return Path(state_dir) / FILE_NAME


def learned(state_dir, base_url, model):
    """The window a server refused beyond, remembered earlier, or None."""
    if not state_dir:
        return None
    try:
        value = json.loads(_path(state_dir).read_text(encoding='utf-8')).get(_key(base_url, model))
    except (OSError, ValueError, AttributeError):
        return None
    window = value.get('window') if isinstance(value, dict) else None
    return window if isinstance(window, int) and not isinstance(window, bool) and window >= MIN_WINDOW else None


def _load(state_dir):
    try:
        value = json.loads(_path(state_dir).read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state_dir, value):
    path = _path(state_dir)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + FILE_NAME + '-', dir=str(path.parent))
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=1)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def remember(state_dir, base_url, model, window):
    """Keep the smaller of the old and the new limit. Never raises: a lost note only costs one more refusal."""
    if not state_dir or not isinstance(window, int) or window < MIN_WINDOW:
        return
    try:
        value = _load(state_dir)
        old = learned(state_dir, base_url, model)
        entry = value.get(_key(base_url, model)) if isinstance(value.get(_key(base_url, model)), dict) else {}
        entry.update({'window': min(window, old) if old else window, 'at': int(time.time())})
        value[_key(base_url, model)] = entry
        _save(state_dir, value)
    except OSError:
        pass


MAX_CHOSEN = 10 * 1024 * 1024


def chosen(state_dir, base_url, model):
    """The window the person set with /window for this endpoint and model, or None."""
    if not state_dir:
        return None
    entry = _load(state_dir).get(_key(base_url, model))
    value = entry.get('chosen') if isinstance(entry, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and MIN_WINDOW <= value <= MAX_CHOSEN else None


def choose(state_dir, base_url, model, window):
    """Set (or with None clear) the person's window. A new choice also forgets an older refusal: the person asked
    for more, the server will say again if it really cannot. Raises OSError when it cannot be written."""
    value = _load(state_dir)
    key = _key(base_url, model)
    entry = value.get(key) if isinstance(value.get(key), dict) else {}
    entry.pop('window', None)
    if window is None:
        entry.pop('chosen', None)
    else:
        entry['chosen'] = int(window)
        entry['at'] = int(time.time())
    if entry:
        value[key] = entry
    else:
        value.pop(key, None)
    _save(state_dir, value)


def parse_window(text):
    """'512k' / '512к' / '1m' / '1м' / '524288' -> tokens, or None."""
    match = re.fullmatch(r'\s*(\d+(?:[.,]\d+)?)\s*([kкKКmмMМ]?)\s*', text or '')
    if not match:
        return None
    number = float(match.group(1).replace(',', '.'))
    unit = match.group(2).lower()
    value = int(number * (1024 if unit in ('k', 'к') else 1024 * 1024 if unit in ('m', 'м') else 1))
    return value if 4096 <= value <= MAX_CHOSEN else None


def label(tokens):
    if tokens >= 1024 * 1024 and tokens % (1024 * 1024) == 0:
        return '%dM' % (tokens // (1024 * 1024))
    return '%dk' % round(tokens / 1024)


def looks_like_ollama(base_url, model):
    """Ollama's own port (11434, or OLLAMA_HOST's), or an Ollama-style «name:tag» model on a local address."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(base_url or '')
        port, host = parts.port, (parts.hostname or '').lower()
    except ValueError:
        return False
    configured = re.search(r':(\d{2,5})', os.environ.get('OLLAMA_HOST', '') or '')
    if port == 11434 or (configured and port == int(configured.group(1))):
        return True
    local = host in ('localhost', '127.0.0.1', '::1') or host.startswith(('192.168.', '10.', '100.')) or host.endswith('.local')
    return local and ':' in str(model or '')


def ollama_window(base_url, model, timeout=1.5):
    """The context an Ollama model really runs with: «num_ctx» of its Modelfile (/api/show). None when the server is
    not Ollama, the model sets no num_ctx, or anything fails. A «…ctx32k» twin answers 32768 here, so a window chosen
    above it (512k) is not believed: Ollama would silently cut the conversation to 32k (25.11)."""
    from urllib.parse import urlsplit, urlunsplit
    from urllib.request import Request, urlopen
    try:
        parts = urlsplit(base_url or '')
        if parts.scheme not in ('http', 'https') or not parts.hostname or not model:
            return None
        root = urlunsplit((parts.scheme, parts.netloc, '', '', ''))
        request = Request(root + '/api/show', data=json.dumps({'model': model}).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
        with urlopen(request, timeout=timeout) as response:
            info = json.loads(response.read(2 * 1024 * 1024).decode('utf-8'))
    except Exception:  # noqa: BLE001 - not Ollama, offline, refused: nothing learned
        return None
    if not isinstance(info, dict):
        return None
    match = re.search(r'(?m)^\s*num_ctx\s+(\d+)\s*$', str(info.get('parameters') or ''))
    if match:
        value = int(match.group(1))
        return value if 512 <= value <= 16 * 1024 * 1024 else None
    return None
