"""The model list behind /models: providers, their models and badges, `/v1/models` lists, profiles for a choice.

Data only, no interface. Nothing here sends a chat request. A provider's `/v1/models` list is fetched only
when the person opens the window with a key set or sets a key up, and is cached in the state dir with the time
it was fetched. Keys never reach this module's files: profiles carry the environment variable's name.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

from .config import ModelProfile, is_loopback, save_profile
from .context_limits import known_window
from . import keystore

NVIDIA_URL = 'https://integrate.api.nvidia.com/v1'
OPENAI_URL = 'https://api.openai.com/v1'
DEFAULT_WINDOW = 32768            # a local server whose window nobody reported (Ollama, LM Studio defaults are small)
REMOTE_DEFAULT_WINDOW = 131072    # a hosted model whose window nobody reported; a refusal teaches the real one
CACHE_NAME = 'model-lists.json'
CACHE_MAX_AGE = 24 * 3600
MAX_LIST_BYTES = 2 * 1024 * 1024

# NVIDIA NIM free tier: the models the preview launcher's probe tried. Window only where it is known.
NVIDIA_FREE = (
    ('nvidia/nemotron-3.5-super-vl-120b-a12b', 131072, 'модель предпросмотра по умолчанию; понимает изображения'),
    ('z-ai/glm-5.3-flash', 262144, 'у разработчика до 1M · беру 256k'),
    ('moonshotai/kimi-k3.1-pro', 262144, 'у разработчика до 1M · беру 256k'),
    ('nvidia/nemotron-3.5-lightning-30b-a3b', 262144, 'у разработчика до 1M · беру 256k'),
    ('nvidia/nemotron-3.5-bolt-e4b', None, ''),
    ('mistralai/mistral-large-4-1t-a52b', 262144, 'у разработчика до 1M · беру 256k'),
)
# Shown only until the real list is fetched with a key: an approximate list, not a promise.
OPENAI_APPROX = (('gpt-6.1-sol', 1050000), ('gpt-6.1-terra', 1050000), ('gpt-6-astra', 1050000), ('gpt-6-luna', 1050000))   # developers.openai.com/docs/models, Nov 2026
OPENAI_SKIP = ('audio', 'realtime', 'transcribe', 'tts', 'image', 'search', 'embedding', 'moderation', 'whisper', 'dall-e')


class ModelList(list):
    """Model ids, plus the windows the server reported for some of them (id -> tokens)."""
    windows = {}


class CatalogError(ValueError):
    """A message for the person, in Russian, never containing a key."""


@dataclass(frozen=True)
class Provider:
    key: str            # 'nvidia' | 'openai' | 'custom:<slug>'
    title: str
    base_url: str
    key_env: str = ''
    free: bool = False


@dataclass(frozen=True)
class Row:
    kind: str           # 'group' | 'model' | 'action' | 'readonly' | 'note'
    provider: str
    text: str
    badges: tuple = ()
    context: int = 0
    note: str = ''
    action: str = ''
    base_url: str = ''
    key_env: str = ''

    @property
    def selectable(self):
        return self.kind in ('model', 'action', 'readonly')

    def haystack(self):
        return ' '.join((self.provider, self.text, ' '.join(self.badges), self.note)).casefold()


# ------------------------------------------------------------------------------------------- providers

@dataclass(frozen=True)
class Server:
    slug: str
    title: str
    base_url: str
    key_env: str = ''


def servers_path():
    return keystore.config_dir() / 'servers.json'


def load_servers():
    try:
        raw = json.loads(servers_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    result = []
    for item in raw if isinstance(raw, list) else []:
        try:
            server = Server(str(item['slug']), str(item['title'])[:60], str(item['base_url']), str(item.get('key_env') or ''))
            check_base_url(server.base_url, bool(server.key_env))
            if server.key_env and keystore.slot_for_env(server.key_env) is None:
                continue
            result.append(server)
        except (KeyError, TypeError, ValueError):
            continue
    return result[:16]


def check_base_url(url, with_key):
    """ModelProfile's own endpoint rules, with a Russian message."""
    url = (url or '').strip().rstrip('/')
    try:
        ModelProfile('probe', url, 'UNICORE_KEY_PROBE' if with_key else '')
    except ValueError:
        if with_key and url.startswith('http://'):
            raise CatalogError('Ключ передаётся только по HTTPS (или на этот компьютер: localhost, 127.0.0.1).') from None
        raise CatalogError('Адрес сервера: http(s)://хост[:порт]/путь, без логина, пароля и параметров — например http://127.0.0.1:8000/v1') from None
    return url


def add_server(title, base_url, with_key):
    """Remember a server (no key here); returns Server. Same address → the existing entry is updated."""
    base_url = check_base_url(base_url, with_key)
    host = urlsplit(base_url).hostname or 'server'
    title = ' '.join((title or '').split())[:60] or host
    slug = re.sub(r'[^a-z0-9]+', '-', (title.casefold()))[:24].strip('-') or 'server'
    slug = (slug + '-' + hashlib.sha256(base_url.encode()).hexdigest()[:6])[:40]
    key_env = keystore.custom_slot(slug).env if with_key else ''
    servers = [item for item in load_servers() if item.base_url != base_url]
    server = Server(slug, title, base_url, key_env)
    servers.append(server)
    _write_json(servers_path(), [vars(item) for item in servers[-16:]])
    return server


def openai_url():
    """OpenAI's API, or the gateway named by OPENAI_BASE_URL (the variable OpenAI's own SDK reads)."""
    return (os.environ.get('OPENAI_BASE_URL') or OPENAI_URL).strip().rstrip('/')


def providers(servers=None):
    result = [Provider('openai', 'OpenAI', openai_url(), keystore.OPENAI.env)]
    for server in load_servers() if servers is None else servers:
        result.append(Provider('custom:' + server.slug, server.title, server.base_url, server.key_env))
    return result


# ------------------------------------------------------------------------------------------- /v1/models

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):     # a key never follows a redirect to another host
        return None


def fetch_models(base_url, key='', *, timeout=10.0, chat_only=False):
    """Model ids from GET {base_url}/models. Raises CatalogError with a message that never contains the key."""
    base_url = check_base_url(base_url, bool(key))
    if key and not keystore.valid_key(key):
        raise CatalogError('Ключ содержит недопустимые символы (пробелы, кириллица или переносы строки).')
    headers = {'Accept': 'application/json', 'User-Agent': 'unicore'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    host = urlsplit(base_url).hostname or ''
    handlers = [_NoRedirect()] + ([ProxyHandler({})] if is_loopback(host) else [])
    try:
        with build_opener(*handlers).open(Request(base_url + '/models', headers=headers, method='GET'), timeout=timeout) as response:
            raw = response.read(MAX_LIST_BYTES + 1)
    except HTTPError as exc:
        code = exc.code
        if code in (401, 403):
            raise CatalogError('Ключ не принят сервером (HTTP ' + str(code) + '). Проверьте ключ и права проекта.') from None
        if code == 404:
            raise CatalogError('Сервер не отдаёт список моделей (HTTP 404 на /models). Проверьте адрес: обычно он кончается на /v1.') from None
        if code == 429:
            raise CatalogError('Сервер просит подождать (HTTP 429, лимит запросов). Попробуйте через минуту.') from None
        raise CatalogError('Сервер ответил ошибкой HTTP ' + str(code) + '.') from None
    except (URLError, OSError, ValueError) as exc:
        reason = getattr(exc, 'reason', exc)
        if 'timed out' in str(reason).lower():
            raise CatalogError('Сервер не ответил за ' + str(int(timeout)) + ' с.') from None
        raise CatalogError('Сервер недоступен: нет соединения с ' + host + '.') from None
    if len(raw) > MAX_LIST_BYTES:
        raise CatalogError('Список моделей слишком большой (больше 2 МБ).')
    try:
        value = json.loads(raw.decode('utf-8'))
        data = value['data'] if isinstance(value, dict) else value
        ids, windows = [], {}
        from .context_limits import from_listing
        for item in data:
            ident = item.get('id') if isinstance(item, dict) else item
            if isinstance(ident, str) and ident not in ids:
                ModelProfile(ident, base_url)       # same rules as a profile's model id
                ids.append(ident)
                window = from_listing(item)
                if window:
                    windows[ident] = window
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise CatalogError('Ответ сервера не похож на список моделей OpenAI-совместимого API.') from None
    if chat_only or host == 'api.openai.com':      # OpenAI lists audio, image and embedding models too
        ids = [ident for ident in ids if ident.startswith(('gpt-', 'o1', 'o3', 'o4', 'chatgpt-'))
               and not any(word in ident for word in OPENAI_SKIP)]
    if not ids:
        raise CatalogError('Сервер вернул пустой список моделей.')
    if any(isinstance(item, dict) and isinstance(item.get('meta'), dict) and 'n_ctx_train' in item['meta'] for item in data):
        # llama.cpp lists the model's training window (n_ctx_train, 1M for Qwen4); what the server really holds per
        # request is its slot's window in /props (6.12, review: -c 262144 -np 2 → 131072 a request)
        served = _served_window(base_url, headers, handlers, timeout)
        if served:
            windows = {ident: served for ident in ids}
    result = ModelList(sorted(ids)[:500])
    result.windows = {ident: windows[ident] for ident in result if ident in windows}
    return result


def _served_window(base_url, headers, handlers, timeout):
    """llama-server's window of one request: /props default_generation_settings.n_ctx (the slot's), or None."""
    parts = urlsplit(base_url)
    root = '%s://%s' % (parts.scheme, parts.netloc)
    try:
        with build_opener(*handlers).open(Request(root + '/props', headers=headers, method='GET'), timeout=min(5.0, timeout)) as response:
            data = json.loads(response.read(MAX_LIST_BYTES).decode('utf-8'))
    except (HTTPError, URLError, OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    settings = data.get('default_generation_settings')
    value = settings.get('n_ctx') if isinstance(settings, dict) else None
    if not isinstance(value, int) or isinstance(value, bool):
        value = data.get('n_ctx')
    return value if isinstance(value, int) and not isinstance(value, bool) and 1024 <= value <= 100_000_000 else None


def cache_path(state_dir):
    return Path(state_dir) / CACHE_NAME


def load_cache(state_dir):
    if state_dir is None:
        return {}
    try:
        value = json.loads(cache_path(state_dir).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    result = {}
    for name, entry in (value.items() if isinstance(value, dict) else ()):
        if (isinstance(entry, dict) and isinstance(entry.get('models'), list) and isinstance(entry.get('fetched_at'), (int, float))
                and isinstance(entry.get('base_url'), str) and all(isinstance(item, str) for item in entry['models'])):
            windows = entry.get('windows')
            entry['windows'] = ({k: v for k, v in windows.items() if isinstance(k, str) and isinstance(v, int)
                                 and not isinstance(v, bool)} if isinstance(windows, dict) else {})
            result[name] = entry
    return result


def save_cache(state_dir, provider_key, base_url, models, now=None):
    if state_dir is None:
        return
    value = load_cache(state_dir)
    value[provider_key] = {'base_url': base_url, 'fetched_at': float(now if now is not None else time.time()),
                           'models': list(models)[:500], 'windows': dict(getattr(models, 'windows', None) or {})}
    _write_json(cache_path(state_dir), value)


def cached(cache, provider):
    entry = cache.get(provider.key)
    if entry is None or entry.get('base_url') != provider.base_url:
        return None
    return entry


def stale(entry, now=None):
    return entry is None or (now if now is not None else time.time()) - entry['fetched_at'] > CACHE_MAX_AGE


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=str(path.parent))
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1)
            stream.write('\n')
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)


# ------------------------------------------------------------------------------------------- rows

def window_label(tokens):
    if not tokens:
        return ''
    if tokens >= 1000000:
        return str(round(tokens / 1048576, 1)).rstrip('0').rstrip('.') + 'M'
    return str(round(tokens / (1000 if tokens % 1000 == 0 else 1024))) + 'k'      # 131072 and 128000 are both 128k


def same_endpoint(a, b):
    return (a or '').rstrip('/') == (b or '').rstrip('/')


LOCAL_TITLE = 'Локально · '          # a server found by /local (local_models.py): its group carries the local actions


def local_actions(provider, found):
    """The rows of «models on this computer»: find or start, download, bring a file."""
    return [Row('action', provider, 'Обновить: найти модели на этом компьютере' if found else 'Найти или запустить модель на этом компьютере',
                note='Ollama / LM Studio', action='local:find'),
            Row('action', provider, 'Подобрать модель под этот компьютер…', note='что уже есть и что скачать — по памяти и видеокарте', action='local:suggest'),
            Row('action', provider, 'Свой сервер llama.cpp: файл .gguf + llama-server, [unicore] держит его сам…',
                note='или взять из вашего .cmd · Обычный / Максимум', action='local:server'),
            Row('action', provider, 'Подключить файл .gguf через Ollama: выбрать файл и окно контекста…', action='local:file'),
            Row('action', provider, 'Скачать по ссылке Hugging Face…', note='файлы GGUF на выбор', action='local:hf')]


def build_rows(current, *, key_state, cache=None, servers=None, host=None, now=None):
    ""
    cache = cache or {}
    rows = []
    def is_current(base_url, model):
        return current is not None and current.model == model and same_endpoint(current.base_url, base_url)
    if host is not None:
        rows.append(Row('group', 'host', 'HOST · Pod / Office', note='маршрут выбирает HOST'))
        main = host.get('main') or (current.model if current is not None else '')
        if main:
            rows.append(Row('readonly', 'host', main, ('через HOST', 'текущая'),
                            current.context_window if current is not None else 0, 'основная модель (main)'))
        for route in host.get('routes') or ():
            if route != main:
                rows.append(Row('readonly', 'host', route, ('через HOST',), 0, 'маршрут Office'))
        rows.append(Row('note', 'host', 'Сменить модель: в HOST — главное меню → модель (main) и маршруты Office. '
                                           'Здесь маршрут не переключается.'))
        return rows
    matched = local_shown = False
    for provider in providers(servers):
        has_key = bool(key_state.get(provider.key))
        if provider.key == 'nvidia':
            rows.append(Row('group', 'nvidia', 'NVIDIA NIM', ('бесплатно',),
                            note='ключ: ' + ('есть' if has_key else 'нет — нужен ключ nvapi-…')))
            for model, window, note in NVIDIA_FREE:
                badges = ['бесплатно']
                if is_current(provider.base_url, model):
                    badges.append('текущая'); matched = True
                if not has_key:
                    badges.append('нужен ключ')
                rows.append(Row('model', 'nvidia', model, tuple(badges), window or 0,
                                note or ('' if window else 'окно не указано · беру ' + window_label(REMOTE_DEFAULT_WINDOW)),
                                base_url=provider.base_url, key_env=provider.key_env))
            rows.append(Row('action', 'nvidia', ('Заменить' if has_key else 'Ввести') + ' ключ NVIDIA', action='key:nvidia'))
            continue
        entry = cached(cache, provider)
        if provider.key == 'openai':
            if has_key and entry is not None:
                stamp = time.strftime('%d.%m %H:%M', time.localtime(entry['fetched_at']))
                rows.append(Row('group', 'openai', 'OpenAI', note='список с сервера, ' + stamp))
                models = [(model, entry['windows'].get(model) or known_window(model) or 128000) for model in entry['models']]
            else:
                rows.append(Row('group', 'openai', 'OpenAI',
                                note='примерный список' + ('' if has_key else ' · ключ: нет')))
                models = list(OPENAI_APPROX)
            for model, window in models:
                badges = []
                if is_current(provider.base_url, model):
                    badges.append('текущая'); matched = True
                if not has_key:
                    badges.append('нужен ключ')
                rows.append(Row('model', 'openai', model, tuple(badges), window,
                                '' if entry is not None and has_key else 'примерно',
                                base_url=provider.base_url, key_env=provider.key_env))
            rows.append(Row('action', 'openai', 'Настроить OpenAI — ключ' if not has_key else 'Заменить ключ OpenAI · обновить список',
                            action='setup:openai'))
            continue
        # a person's own server
        host = urlsplit(provider.base_url).netloc
        rows.append(Row('group', provider.key, provider.title, note=host + (' · ключ: ' + ('есть' if has_key else 'нет') if provider.key_env else '')))
        for model in (entry['models'] if entry is not None else ()):
            badges = []
            if is_current(provider.base_url, model):
                badges.append('текущая'); matched = True
            if provider.key_env and not has_key:
                badges.append('нужен ключ')
            reported = entry['windows'].get(model) if entry is not None else None
            known = None if reported else known_window(model)
            local = is_loopback(urlsplit(provider.base_url).hostname or '')
            fallback = DEFAULT_WINDOW if local else REMOTE_DEFAULT_WINDOW
            note = ('' if reported else 'окно по данным разработчика' if known else
                    'окно не сообщается · беру ' + window_label(fallback) + ', предел уточню по ответу сервера')
            rows.append(Row('model', provider.key, model, tuple(badges), reported or known or 0, note,
                            base_url=provider.base_url, key_env=provider.key_env))
        if entry is None:
            rows.append(Row('note', provider.key, 'Список моделей ещё не получен.'))
        if provider.title.startswith(LOCAL_TITLE):
            rows += local_actions(provider.key, found=True)      # the models of this computer and what can be done with them
            local_shown = True
            continue
        rows.append(Row('action', provider.key, 'Обновить список моделей', action='refresh:' + provider.key))
    if not local_shown:
        rows.append(Row('group', 'local', 'На этом компьютере', ('без ключа',), note='Ollama, LM Studio · работает на вашей видеокарте, без интернета'))
        rows += local_actions('local', found=False)
    if current is not None and not matched:
        host = urlsplit(current.base_url).netloc
        rows.insert(0, Row('group', 'current', 'Текущий профиль', note=host))
        rows.insert(1, Row('model', 'current', current.model, ('текущая',), current.context_window,
                           'из файла профиля', base_url=current.base_url, key_env=current.api_key_env))
    rows.append(Row('group', 'custom', 'Свой сервер (OpenAI-совместимый)', note='vLLM, SGLang, Ollama, LM Studio, прокси'))
    rows.append(Row('action', 'custom', 'Добавить сервер по адресу…', action='setup:custom'))
    return rows


def filter_rows(rows, query):
    """Rows matching the query; a group stays when any of its rows matches."""
    query = (query or '').casefold().strip()
    if not query:
        return list(rows)
    result, group, group_hit = [], None, False
    for row in rows:
        if row.kind == 'group':
            group, group_hit = row, query in row.haystack()
            continue
        if group_hit or query in row.haystack():
            if group is not None and group not in result:
                result.append(group)
            result.append(row)
    return result


# ------------------------------------------------------------------------------------------- profiles

def profile_for(row, current=None):
    local = is_loopback(urlsplit(row.base_url or '').hostname or '')
    window = row.context or (DEFAULT_WINDOW if local else REMOTE_DEFAULT_WINDOW)
    timeout = current.timeout if current is not None else 300.0
    return ModelProfile(model=row.text, base_url=row.base_url.rstrip('/'), api_key_env=row.key_env,
                        context_window=window, max_output=min(32768, window, max(1024, window // 4)),
                        timeout=max(float(timeout), 120.0),
                        slots=max(3, current.slots if current is not None else 1))   # office executors in parallel


def models_dir():
    return keystore.config_dir() / 'models'


def write_profile(profile):
    """A profile file for the chosen model under ~/.config/unicore/models/ (env name, never a key)."""
    slug = re.sub(r'[^a-z0-9]+', '-', profile.model.casefold()).strip('-')[:60] or 'model'
    digest = hashlib.sha256((profile.base_url + '\n' + profile.model).encode()).hexdigest()[:8]
    path = models_dir() / (slug + '-' + digest + '.json')
    save_profile(path, profile)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def short_name(model):
    """'nvidia/nemotron-3.5-super-vl-120b-a12b' -> 'nemotron-3.5-super-vl-120b-a12b'."""
    return model.rsplit('/', 1)[-1] if model else model
