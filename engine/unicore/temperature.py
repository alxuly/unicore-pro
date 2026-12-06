"""Temperature of the model's answers (3.12): how much it varies and invents.

Three ways, one setting (runtime_settings 'temperature'):
- 'model' (default) — what the model's authors recommend. For a model [unicore] knows (PRESETS: Qwen3.8, Qwen3) that
  is sent with every request — a local server's own defaults are not the model's (llama-server: 0.8, top_k 40;
  Qwen3.8 is made for 1.0, top_p 0.95, top_k 20). The model is recognised by its name, by the file of your own
  llama.cpp server or by what the server says about itself (/props: an alias «qwen» hides «Qwen3.8» in the file
  name). An unknown model gets nothing: its server's settings stay;
- a number 0–2 — every request of the main conversation and its executors;
- 'auto' — the agent picks it for each request from what is going on:
  · reading tool results, editing, running checks — 0.2: the next step must be exact;
  · a task or a question about code — 0.3;
  · explaining, comparing, planning — 0.5;
  · ideas, names, texts, variants — 0.8;
  · the same tool call three times in a row (a loop) — 0.6, to step out of it.
  For a known model these move around its own value instead (Qwen3.8, made for 1.0: 0.7 … 1.1).
The last choice is kept with its reason for the status line («температура 0.2 · правки»).

A model that refuses the parameter (HTTP 400) is asked again without it once and remembered for the rest of the run.
"""
import json
import re
import threading

AUTO = 'auto'
MODEL = 'model'
LOW, HIGH = 0.0, 2.0

CREATIVE = re.compile(r'придума|иде[июя]|вариант|назва|слоган|стих|рассказ|сочин|текст для|креатив|brainstorm|'
                      r'imagine|ideas?\b|names?\b|story|poem|slogan|invent', re.IGNORECASE)
EXPLAIN = re.compile(r'объясн|почему|зачем|как работает|расскаж|сравни|план|что лучше|посоветуй|разбер|'
                     r'explain|why\b|compare|plan\b|which is better', re.IGNORECASE)

# (pattern, thinking mode, instruct mode, name). Sources: the model cards (Qwen3.8: Hugging Face Qwen/Qwen3.8-27B,
# «Best Practices»; Qwen3: Qwen/Qwen3-*). Thinking is the default of both; «Instruct» / «no-think» in the name — the other.
PRESETS = (
    (re.compile(r'qwen[-_ ]?3[._]8', re.IGNORECASE),
     {'temperature': 1.0, 'top_p': 0.95, 'top_k': 20, 'min_p': 0.0, 'presence_penalty': 0.0},
     {'temperature': 0.7, 'top_p': 0.8, 'top_k': 20, 'min_p': 0.0, 'presence_penalty': 1.5}, 'Qwen3.8'),
    # Qwen4 and the newer Qwen3.x (6.12, a friend's review: Qwen4-35B-A3B on llama.cpp got the server's 0.8 / top_k 40
    # and slipped into Chinese words; the authors' 1.0 / 0.95 / top_k 20 / min_p 0)
    (re.compile(r'qwen[-_ ]?(?:3[._][5-79]|[4-9])(?![\d])', re.IGNORECASE),
     {'temperature': 1.0, 'top_p': 0.95, 'top_k': 20, 'min_p': 0.0, 'presence_penalty': 0.0},
     {'temperature': 0.7, 'top_p': 0.8, 'top_k': 20, 'min_p': 0.0, 'presence_penalty': 1.5}, 'Qwen4'),
    (re.compile(r'qwen[-_ ]?3(?![._]?\d)', re.IGNORECASE),
     {'temperature': 0.6, 'top_p': 0.95, 'top_k': 20, 'min_p': 0.0},
     {'temperature': 0.7, 'top_p': 0.8, 'top_k': 20, 'min_p': 0.0}, 'Qwen3'),
)
INSTRUCT = re.compile(r'instruct|no[-_ ]?think|non[-_ ]?think', re.IGNORECASE)
OFFSETS = {'правки и проверки': -0.3, 'задача по коду': -0.2, 'задача': -0.2, 'объяснение и план': -0.1,
           'идеи и тексты': 0.1, 'выход из повтора': 0.1}

_lock = threading.Lock()
_last = {'value': None, 'reason': '', 'preset': ''}
_known = {}                               # (base_url, model) -> (name, params) or None
_refused = set()                          # models (base_url + name) that answered 400 to a temperature


def setting():
    """'model', 'auto' or a number."""
    try:
        from . import runtime_settings
        value = runtime_settings.get('temperature')
    except Exception:  # noqa: BLE001
        value = None
    if value in (None, '', MODEL):
        return MODEL
    if value == AUTO:
        return AUTO
    try:
        return min(HIGH, max(LOW, float(value)))
    except (TypeError, ValueError):
        return MODEL


def parse(text):
    """What the person typed (/temperature 0.4 · auto · model) as a setting value, or None when it is not one."""
    word = str(text or '').strip().lower().replace(',', '.')
    if word in ('auto', 'авто', 'сам', 'agent'):
        return AUTO
    if word in ('model', 'default', 'модель', 'по умолчанию', 'off', 'выкл'):
        return MODEL
    try:
        number = float(word)
    except ValueError:
        return None
    return round(min(HIGH, max(LOW, number)), 2) if LOW <= number <= HIGH else None


def _text(message):
    content = message.get('content') if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(part.get('text', '') for part in content if isinstance(part, dict))
    return ''


def _calls(message):
    calls = message.get('tool_calls') if isinstance(message, dict) else None
    out = []
    for call in calls or ():
        function = call.get('function') if isinstance(call, dict) else None
        if isinstance(function, dict):
            out.append((function.get('name'), function.get('arguments')))
    return tuple(out)


def choose(messages):
    """(temperature, reason in a few words) for the next request, from the conversation so far."""
    messages = [message for message in messages or () if isinstance(message, dict)]
    if not messages:
        return 0.3, 'задача'
    calls = [_calls(message) for message in messages if message.get('role') == 'assistant' and _calls(message)]
    if len(calls) >= 3 and calls[-1] == calls[-2] == calls[-3]:
        return 0.6, 'выход из повтора'
    last = messages[-1]
    if last.get('role') == 'tool':
        return 0.2, 'правки и проверки'
    asked = next((_text(message) for message in reversed(messages) if message.get('role') == 'user'), '')
    asked = asked[-2000:]
    if CREATIVE.search(asked):
        return 0.8, 'идеи и тексты'
    if EXPLAIN.search(asked):
        return 0.5, 'объяснение и план'
    return 0.3, 'задача по коду'


def _server_model(base_url):
    """The model file a local llama.cpp server names in /props (the alias may say nothing), or ''."""
    from urllib.parse import urlsplit
    from urllib.request import ProxyHandler, Request, build_opener
    parts = urlsplit(base_url or '')
    if parts.hostname not in ('127.0.0.1', 'localhost', '::1'):
        return ''
    root = '%s://%s' % (parts.scheme or 'http', parts.netloc)
    try:
        with build_opener(ProxyHandler({})).open(Request(root + '/props'), timeout=1.0) as response:
            data = json.loads(response.read(1_000_000).decode('utf-8'))
    except Exception:  # noqa: BLE001 - not llama.cpp, or not up yet: the name decides
        return ''
    if not isinstance(data, dict):
        return ''
    settings = data.get('default_generation_settings') if isinstance(data.get('default_generation_settings'), dict) else {}
    return str(data.get('model_path') or settings.get('model') or '')


def preset(profile, extra=()):
    """(name, recommended sampling) of a model [unicore] knows, or None. `extra`: more names for it (a file)."""
    import time
    key = (getattr(profile, 'base_url', ''), getattr(profile, 'model', ''))
    cached = _known.get(key)
    if cached is None or extra or (cached[0] is None and time.monotonic() - cached[1] > 30):
        names = [str(key[1] or '')] + [str(item) for item in extra]
        found = _match(names)
        if found is None and not extra:
            found = _match([_server_model(key[0])])     # a server still loading says nothing: asked again in 30 s
        _known[key] = (found, time.monotonic())
    return _known[key][0]


def _match(names):
    text = ' '.join(name.replace('\\', '/').rsplit('/', 1)[-1] for name in names if name)
    for pattern, thinking, instruct, name in PRESETS:
        if pattern.search(text):
            return (name + (' · без размышлений' if INSTRUCT.search(text) else ''),
                    dict(instruct if INSTRUCT.search(text) else thinking))
    return None


def sampling(messages, profile):
    """What to send with this request: {'temperature': …, and for a known model its top_p, top_k…} or {}."""
    value = setting()
    key = (getattr(profile, 'base_url', ''), getattr(profile, 'model', ''))
    if key in _refused or fixed_by_model(profile):
        return {}
    known = preset(profile)
    params = dict(known[1]) if known else {}
    base = params.get('temperature')
    if value == MODEL:
        reason = ('рекомендация ' + known[0]) if known else ''
        chosen = base
    elif value == AUTO:
        chosen, reason = choose(messages)
        if base is not None:                     # around the model's own value: Qwen3.8 is made for 1.0
            chosen = round(min(HIGH, max(0.1, base + OFFSETS.get(reason, 0.0))), 2)
            if base >= 0.9:                      # a thinking model near greedy loops in its reasoning (6.12)
                chosen = max(0.6, chosen)
    else:
        chosen, reason = value, 'задана в настройках'
    with _lock:
        _last.update(value=chosen, reason=reason, preset=known[0] if known else '')
    if chosen is None:
        return {}
    params['temperature'] = chosen
    from urllib.parse import urlsplit
    if (urlsplit(getattr(profile, 'base_url', '') or '').hostname or '') == 'api.openai.com':
        params = {'temperature': chosen}          # OpenAI's own API takes no top_k / min_p
    return params


def for_request(messages, profile):
    """The temperature this request goes with, or None (the model's server decides)."""
    return sampling(messages, profile).get('temperature')


def fixed_by_model(profile):
    """OpenAI's reasoning models take only their own temperature: nothing is sent to them."""
    from urllib.parse import urlsplit
    host = urlsplit(getattr(profile, 'base_url', '') or '').hostname or ''
    name = str(getattr(profile, 'model', '') or '').lower()
    return host == 'api.openai.com' and bool(re.match(r'(o\d|gpt-5)', name))


def refused(profile):
    """The model answered 400 to a request with a temperature: not sent to it again in this run."""
    _refused.add((getattr(profile, 'base_url', ''), getattr(profile, 'model', '')))


def last():
    with _lock:
        return dict(_last)


def describe():
    value = setting()
    seen = last()
    if value == MODEL:
        return 'как у модели' + ((' · ' + seen['preset'] + ': %.2g' % seen['value']) if seen.get('preset') and seen['value'] is not None else '')
    if value == AUTO:
        return 'авто — агент выбирает по ситуации' + ((' · сейчас %.1f (%s)' % (seen['value'], seen['reason']))
                                                   if seen['value'] is not None else '')
    return '%.2g' % value


def command(tui, argument):
    """/temperature [число 0–2 | auto | model]."""
    from . import runtime_settings
    word = (argument or '').strip()
    if not word:
        tui.notice('Температура: %s. /temperature 0.3 — точнее (код), 0.8 — живее (идеи и тексты), /temperature auto — агент '
                   'выбирает сам по ситуации, /temperature model — как задумали авторы модели.' % describe())
        return True
    value = parse(word)
    if value is None:
        tui.notice('Температура — число от 0 до 2, auto или model.')
        return False
    runtime_settings.set_value('temperature', value)
    tui.notice('Температура: ' + describe() + '.')
    return True


def snapshot():
    return json.dumps({'setting': setting(), 'last': last()})
