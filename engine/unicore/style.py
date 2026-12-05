"""How the person writes — measured, not guessed (3.12).

Before, the tone (tone.py, «Адаптивность») only mirrored the latest messages: every new session started neutral and
had to be taught again. Here every message the person TYPES (never imported, attached or interface-sent text, never
a /command) updates a small running profile, counted without any model request:

- language (the share of Latin letters), length (words), register (formal markers: «Вы», «пожалуйста»,
  «здравствуйте»; casual ones: «ты», «го», «норм», «пж»), strong words, emoji, lowercase starts, no final punctuation.

The profile is a moving average that follows the person as they change (recent messages weigh more). It goes into the
tone note of every request (tone.py), so a new session answers in their manner from the first message, and /me shows
it. Stored next to the memory: state/memory/style.json (0600). Nothing of the text itself is kept — only numbers.
Off with the memory (--no-memory, Office, managed copies) and when «Адаптивность» is off.
"""
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

FILE_NAME = 'style.json'
MIN_MESSAGES = 3           # below this the profile is not used: too little to go on
FLOOR = 0.12               # weight of a new message once the history is long (≈ the last 8 messages matter most)

_FORMAL = re.compile(r'(?:^|[\s,.!?])(?:Вы|Вас|Вам|Вами|Ваш\w*)\b|пожалуйста|будьте добры|благодар\w+|здравствуйте|'
                     r'добр(?:ый|ое|ого) (?:день|утро|вечер)|уважаем\w+|не могли бы|прошу вас|\bkindly\b|\bcould you please\b|'
                     r'\bdear\b|\bregards\b')
_CASUAL = re.compile(r'(?:^|[\s,.!?])(?:ты|тебя|тебе|го|норм\w*|ок|окей|щас|чё|чо|че|давай|плиз|пж|пжл|спс|ну|хз|кста|'
                     r'лол|ваще|прям|типа|короч\w*|ага|неа|бро|братан|йоу|сорян|збс|кек|тип|мб|хелп|юзай|глянь|'
                     r'gonna|wanna|lol|pls|plz|thx|yo|nah|yep|btw|imo)(?=$|[\s,.!?])', re.I)
_STRONG = re.compile(r'(?:^|[^\w])(?:бля\w*|сук[аио]\w*|ху[йеёя]\w*|пизд\w*|нахуй|нахер|похуй|охуе\w*|'
                     r'(?:за|от|вы|на|по|у|съ|до|раз|при|под|об|пере)?[ьъ]?[её]б(?:а|у|и|л|н|ыв|ну)\w*|'
                     r'fuck\w*|shit\w*|damn|wtf)', re.I)
_EMOJI = re.compile('[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF]')
_LETTER = re.compile(r'[^\W\d_]', re.U)
_LATIN = re.compile(r'[A-Za-z]')
_WORD = re.compile(r'\w+', re.U)
_CODE = re.compile(r'```.*?```|`[^`\n]*`|https?://\S+|(?:[\w.-]+/)+[\w.-]+|\S+\.(?:py|js|ts|json|md|txt|sh|cmd|toml|yml)\b',
                   re.S)

_lock = threading.Lock()


def features(text):
    """Numbers for one typed message, or None when there is nothing to learn from (empty, a /command, only code)."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or raw.startswith('/') or raw.startswith('!'):
        return None
    prose = _CODE.sub(' ', raw)[:4000]
    words = _WORD.findall(prose)
    letters = _LETTER.findall(prose)
    if len(words) < 1 or len(letters) < 2:
        return None
    first = next((char for char in prose if char.isalpha()), '')
    return {
        'words': float(len(words)),
        'latin': len(_LATIN.findall(prose)) / max(1, len(letters)),
        'formal': 1.0 if _FORMAL.search(prose) else 0.0,
        'casual': 1.0 if _CASUAL.search(prose) else 0.0,
        'strong': 1.0 if _STRONG.search(prose) else 0.0,
        'emoji': 1.0 if _EMOJI.search(raw) else 0.0,
        'lower': 1.0 if first and first.islower() else 0.0,
        'bare': 0.0 if re.search(r'[.!?…)]\s*$', prose.strip()) else 1.0,
    }


def _path(state_dir):
    return Path(state_dir) / 'memory' / FILE_NAME


def load(state_dir):
    try:
        data = json.loads(_path(state_dir).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'count': 0, 'avg': {}}
    if not isinstance(data, dict) or not isinstance(data.get('avg'), dict):
        return {'count': 0, 'avg': {}}
    return data


def _save(state_dir, data):
    path = _path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix='.style-')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(data, out)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def observe(state_dir, text):
    """Fold one typed message into the profile. Returns the new profile (or None when the message taught nothing)."""
    values = features(text)
    if values is None or state_dir is None:
        return None
    with _lock:
        data = load(state_dir)
        count = int(data.get('count') or 0) + 1
        weight = max(1.0 / count, FLOOR)
        avg = data['avg']
        for key, value in values.items():
            old = avg.get(key)
            avg[key] = value if not isinstance(old, (int, float)) else old + (value - old) * weight
        data.update(count=count, avg=avg, updated=int(time.time()))
        _save(state_dir, data)
        return data


def forget(state_dir):
    try:
        _path(state_dir).unlink()
    except OSError:
        pass


def _share(value):
    return '%d%%' % round(100 * value)


def traits(data):
    """[(Russian label, model-facing hint)] of the profile; empty below MIN_MESSAGES."""
    if not isinstance(data, dict) or int(data.get('count') or 0) < MIN_MESSAGES:
        return []
    avg = data.get('avg') or {}
    get = lambda key: float(avg.get(key) or 0.0)  # noqa: E731
    out = []
    latin = get('latin')
    if latin < 0.3:
        out.append(('пишет по-русски', 'writes in Russian: answer in Russian'))
    elif latin > 0.7:
        out.append(('пишет по-английски', 'writes in English: answer in English'))
    else:
        out.append(('мешает русский и английский', 'mixes Russian and English: answer in Russian, keep technical terms as they write them'))
    words = get('words')
    if words <= 12:
        out.append(('коротко (≈%d слов)' % round(words), 'writes very briefly (≈%d words): keep answers short and to the point, no preamble' % round(words)))
    elif words >= 60:
        out.append(('развёрнуто (≈%d слов)' % round(words), 'writes at length (≈%d words): detailed answers are welcome' % round(words)))
    else:
        out.append(('средне (≈%d слов)' % round(words), 'messages of ≈%d words: answers of moderate length' % round(words)))
    formal, casual = get('formal'), get('casual')
    if formal >= 0.35 and formal > casual:
        out.append(('официально, на «Вы»', 'formal register (polite «Вы»): answer formally and politely'))
    elif casual >= 0.3:
        out.append(('неформально, на «ты»', 'casual register («ты», slang): answer plainly and relaxed, no officialese'))
    else:
        out.append(('нейтрально', 'neutral register'))
    strong = get('strong')
    if strong >= 0.08:
        out.append(('крепкие слова — ' + _share(strong) + ' сообщений',
                    'uses strong words in about %s of messages (swearing is fine with them)' % _share(strong)))
    if get('emoji') >= 0.2:
        out.append(('эмодзи', 'uses emoji'))
    if get('lower') >= 0.6 and get('bare') >= 0.6:
        out.append(('строчными, без точек', 'writes in lowercase without final punctuation: a loose, chat-like manner'))
    return out


def note(state_dir):
    """The model-facing lines for the tone note, '' when the profile is too young."""
    data = load(state_dir) if state_dir is not None else None
    items = traits(data)
    if not items:
        return ''
    return ('How the person usually writes (measured by [unicore] from their last %d typed messages; their latest '
            'message wins where it differs):\n' % int(data['count'])) + '\n'.join('- ' + hint for _, hint in items)


def describe(state_dir):
    """Russian text for /me."""
    data = load(state_dir)
    items = traits(data)
    if not items:
        return ('Как вы пишете: пока мало сообщений (%d из %d) — профиль появится сам.'
                % (int(data.get('count') or 0), MIN_MESSAGES))
    return ('Как вы пишете (по %d вашим сообщениям, считается без модели, хранятся только числа): '
            % int(data['count'])) + ' · '.join(label for label, _ in items)
