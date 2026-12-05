"""The update channel from GitHub: check, download, verify, stage. Switching versions is update_apply.py's job
and happens only at the next start (the launchers run it), never under a running process.

Trust model, said plainly in /git-update: a release is accepted when its zip matches the SHA-256 listed in the
release's SHA256SUMS asset, both fetched over HTTPS from GitHub (with the person's token for a private
repository). That proves the files are what GitHub serves for that repository, not who published them: whoever
can publish releases there can publish an update. With a signing key configured (`signing_key`: a minisign
public key «RW…» or an SSH public key «ssh-ed25519 …»), SHA256SUMS must also carry a valid signature
(SHA256SUMS.minisig / SHA256SUMS.sig) and nothing is accepted without one.

The token (a fine-grained GitHub token, read-only Contents) lives only in the OS key store (keystore.py,
service «unicore-github-update»). It is never put into the environment, settings, logs, the transcript or
model-visible text, and is sent only to api.github.com / github.com / objects.githubusercontent.com over HTTPS;
a redirect elsewhere is followed without it.
"""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit
import uuid
import zipfile

from . import keystore
from . import update_apply as applier

TOKEN = keystore.Slot('unicore-github-update', 'github', 'UNICORE_GITHUB_UPDATE_TOKEN', 'GitHub update token')
API = 'https://api.github.com'
TOKEN_HOSTS = frozenset(('api.github.com', 'github.com', 'objects.githubusercontent.com'))
TEST_API_ENV = 'UNICORE_UPDATE_INSECURE_TEST_API'   # tests only: a plain-http fake GitHub on the loopback
REPO_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}')
BRANCH_RE = re.compile(r'[A-Za-z0-9._/-]{1,100}')
TAG_RE = re.compile(r'^(?:unicore-)?[vVrR]?(\d{1,4}(?:\.\d{1,4}){1,3})$')
AUTO = ('download', 'notify', 'apply')
AUTO_LABELS = {'download': 'скачивать и проверять сам, переключать — с вашего согласия',
               'notify': 'только сообщать о новой версии',
               'apply': 'скачивать, проверять и переключать при следующем запуске'}
DEFAULT_REPO = 'alxuly/unicore-pro'
DEFAULTS = {'repo': DEFAULT_REPO, 'channel': 'releases', 'auto': 'download', 'enabled': True, 'every_hours': 6, 'every_start': True,
            'signing_key': ''}
MAX_JSON = 2 * 1024 * 1024
MAX_SUMS = 64 * 1024
MAX_SIG = 16 * 1024
MAX_ZIP = 400 * 1024 * 1024
MAX_UNPACKED = 1536 * 1024 * 1024
MAX_ENTRIES = 30000
MAX_RATIO = 250
SIGNER_ID = 'unicore-release'
_lock = threading.Lock()


class UpdateError(Exception):
    """A message for the person, in Russian; never carries the token."""


def display(version):
    return 'R' + version if version else '?'


def version_key(version):
    return tuple(int(part) for part in version.split('.')) + (0,) * (4 - version.count('.') - 1)


def newer(candidate, current):
    if not candidate:
        return False
    if not current:
        return True
    return version_key(candidate) > version_key(current)


def zip_name(version):
    return 'unicore-R' + version + '.zip'


def top_folder(version):
    return 'unicore-R' + version


# ------------------------------------------------------------------ settings and state (no secrets)

def settings_path():
    return keystore.config_dir() / 'update.json'


def state_path():
    return keystore.config_dir() / 'update-state.json'


def _read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_private(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex[:8] + '.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as out:
        json.dump(data, out, ensure_ascii=False, indent=1)
    os.replace(temporary, path)


def load_settings():
    data = dict(DEFAULTS)
    stored = _read_json(settings_path())
    for key, default in DEFAULTS.items():
        if key in stored and isinstance(stored[key], type(default)):
            data[key] = stored[key]
    if not REPO_RE.fullmatch(data['repo'] or '-'):
        data['repo'] = ''
    if data['auto'] not in AUTO:
        data['auto'] = 'download'
    if not valid_channel(data['channel']):
        data['channel'] = 'releases'
    data['every_hours'] = max(1, min(168, int(data['every_hours'])))
    return data


def save_settings(**changes):
    data = load_settings()
    data.update(changes)
    _write_private(settings_path(), {key: data[key] for key in DEFAULTS})
    return load_settings()


def load_state():
    return _read_json(state_path())


def save_state(**changes):
    data = load_state()
    data.update(changes)
    try:
        _write_private(state_path(), data)
    except OSError:
        pass
    return data


def valid_channel(channel):
    if channel == 'releases':
        return True
    return isinstance(channel, str) and channel.startswith('branch:') and bool(BRANCH_RE.fullmatch(channel[7:])) \
        and '..' not in channel


def channel_label(channel):
    return 'выпуски (releases)' if channel == 'releases' else 'ветка ' + channel[7:] + ' (выпуски этой ветки)'


def parse_channel(text):
    text = (text or '').strip()
    if text in ('', 'releases', 'release', 'выпуски'):
        return 'releases'
    branch = text[7:] if text.startswith('branch:') else text
    channel = 'branch:' + branch
    if not valid_channel(channel):
        raise UpdateError('Канал: releases или имя ветки (латиница, цифры, . _ - /).')
    return channel


def parse_repo(text):
    text = (text or '').strip()
    match = re.fullmatch(r'(?:https?://github\.com/)?([^/\s]+/[^/\s]+?)(?:\.git)?/?', text)
    repo = match.group(1) if match else text
    if not REPO_RE.fullmatch(repo):
        raise UpdateError('Репозиторий: owner/name, например acme/unicore.')
    return repo


# ------------------------------------------------------------------ the installation

def install_root():
    return applier.find_root(__file__)


def current_version(root=None):
    root = install_root() if root is None else root
    if root is not None:
        version = applier.installed_version(root)
        if version:
            return version
    here = Path(__file__).resolve()
    for candidate in (here.parents[2], here.parents[3] / 'host' / 'src' / 'host' if len(here.parents) > 3 else None):
        if candidate is not None and candidate.name == 'host':
            version = applier.read_version(candidate)
            if version:
                return version
    return ''


def staged_version(root):
    """The newest verified staged release in ROOT/.updates, or ''."""
    if root is None:
        return ''
    best = ''
    try:
        entries = list(applier.updates_dir(root).iterdir())
    except OSError:
        return ''
    for entry in entries:
        if applier.VERSION_RE.fullmatch(entry.name) and (entry / 'VERIFIED').is_file() and newer(entry.name, best):
            best = entry.name
    return best


# ------------------------------------------------------------------ HTTP with a guarded token

def _test_api():
    value = os.environ.get(TEST_API_ENV, '').strip().rstrip('/')
    if not value:
        return ''
    parts = urlsplit(value)
    if parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', 'localhost') or parts.path not in ('', '/'):
        raise UpdateError('Тестовый адрес GitHub разрешён только на этом компьютере (http://127.0.0.1:порт).')
    return value


def api_base():
    return _test_api() or API


def _secure(parts):
    if parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password:
        return True
    test = _test_api()
    return bool(test) and parts.scheme == 'http' and parts.hostname in ('127.0.0.1', 'localhost')


def token_allowed(url):
    """The token goes only to GitHub's own hosts over HTTPS (or the loopback fake in tests)."""
    parts = urlsplit(url)
    test = _test_api()
    if test:
        return parts.scheme == 'http' and parts.netloc == urlsplit(test).netloc
    return parts.scheme == 'https' and parts.hostname in TOKEN_HOSTS and parts.port in (None, 443) \
        and not parts.username and not parts.password


def _when(stamp):
    try:
        return time.strftime('%H:%M', time.localtime(int(stamp)))
    except (TypeError, ValueError, OverflowError):
        return ''


def _http_error(response, what):
    code = response.status_code
    remaining = response.headers.get('x-ratelimit-remaining')
    if code in (403, 429) and (remaining == '0' or code == 429):
        reset = _when(response.headers.get('x-ratelimit-reset'))
        return UpdateError('GitHub: исчерпан лимит запросов' + (' до ' + reset if reset else '') +
                           '. Без токена — 60 запросов в час; с токеном — 5000. Проверю позже.')
    if code == 401:
        return UpdateError('GitHub не принял токен (401): он неверный или истёк. /git-update setup — ввести новый.')
    if code == 403:
        return UpdateError('GitHub отказал в доступе (403) к ' + what + '. Токену нужен доступ Contents: Read к этому репозиторию.')
    if code == 404:
        return UpdateError('GitHub: ' + what + ' не найден (404). Проверьте owner/name; для приватного '
                           'репозитория нужен токен с доступом Contents: Read.')
    if 500 <= code < 600:
        return UpdateError('GitHub временно не отвечает (' + str(code) + '). Проверю позже.')
    return UpdateError('GitHub ответил ' + str(code) + ' на запрос ' + what + '.')


def _client():
    import httpx
    return httpx.Client(follow_redirects=False, timeout=httpx.Timeout(30.0, connect=15.0), trust_env=True)


def fetch(url, token, *, accept, cap, what, sink=None):
    """GET with redirects followed by hand: the token only to allowed hosts, HTTPS only.
    Returns bytes, or writes into `sink` (a binary file) and returns the number of bytes."""
    import httpx
    with _client() as client:
        for _ in range(6):
            parts = urlsplit(url)
            if not _secure(parts):
                raise UpdateError('Небезопасный адрес загрузки (' + (parts.scheme or '?') + '://' + (parts.hostname or '?') +
                                  '): обновления берутся только по HTTPS.')
            headers = {'Accept': accept, 'User-Agent': 'unicore-updater', 'X-GitHub-Api-Version': '2022-11-28'}
            if token and token_allowed(url):
                headers['Authorization'] = 'Bearer ' + token
            try:
                with client.stream('GET', url, headers=headers) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get('location', '')
                        if not location:
                            raise UpdateError('GitHub прислал пустое перенаправление.')
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise _http_error(response, what)
                    declared = response.headers.get('content-length')
                    if declared and declared.isdigit() and int(declared) > cap:
                        raise UpdateError('Слишком большой файл: ' + what + '.')
                    size, chunks = 0, []
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > cap:
                            raise UpdateError('Слишком большой файл: ' + what + '.')
                        if sink is None:
                            chunks.append(chunk)
                        else:
                            sink.write(chunk)
                    return b''.join(chunks) if sink is None else size
            except httpx.HTTPError as exc:
                raise UpdateError('Нет связи с GitHub (' + type(exc).__name__ + '). Проверьте интернет; проверю позже.') from None
        raise UpdateError('Слишком много перенаправлений при загрузке ' + what + '.')


def get_json(path, token):
    data = fetch(api_base() + path, token, accept='application/vnd.github+json', cap=MAX_JSON, what=path.split('?')[0])
    try:
        return json.loads(data)
    except ValueError:
        raise UpdateError('GitHub прислал непонятный ответ.') from None


# ------------------------------------------------------------------ releases

@dataclass
class Release:
    version: str
    tag: str
    name: str = ''
    assets: dict = field(default_factory=dict)      # name -> {'url', 'size'}
    prerelease: bool = False

    def asset(self, name):
        return self.assets.get(name)


def _release(item):
    if not isinstance(item, dict) or item.get('draft'):
        return None
    match = TAG_RE.match(str(item.get('tag_name', '')))
    if not match:
        return None
    assets = {}
    for asset in item.get('assets') or []:
        if isinstance(asset, dict) and isinstance(asset.get('name'), str) and isinstance(asset.get('url'), str):
            assets[asset['name']] = {'url': asset['url'], 'size': int(asset.get('size') or 0)}
    return Release(match.group(1), str(item['tag_name']), str(item.get('name') or '')[:120], assets,
                   bool(item.get('prerelease')))


def latest_release(settings, token):
    """The newest release of the configured channel, or None when there is none yet."""
    repo = settings['repo']
    if not repo:
        raise UpdateError('Канал обновлений не настроен: /git-update setup.')
    if settings['channel'] == 'releases':
        try:
            return _release(get_json('/repos/' + repo + '/releases/latest', token))
        except UpdateError as exc:
            if '(404)' in str(exc):
                get_json('/repos/' + repo, token)          # the repository is there: just no release yet
                return None
            raise
    branch = settings['channel'][7:]
    items = get_json('/repos/' + repo + '/releases?per_page=30', token)
    best = None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get('target_commitish') == branch:
            release = _release(item)
            if release is not None and (best is None or newer(release.version, best.version)):
                best = release
    return best


# ------------------------------------------------------------------ verification

def parse_sums(text):
    sums = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-fA-F]{64}) [ *]?(\S+)', line.strip())
        if match:
            sums[match.group(2)] = match.group(1).lower()
    return sums


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def signature_kind(key):
    key = (key or '').strip()
    if not key:
        return ''
    if key.startswith(('ssh-', 'ecdsa-', 'sk-')):
        return 'ssh'
    if key.startswith('RW') or key.startswith('untrusted comment:'):
        return 'minisign'
    return 'unknown'


def signature_asset(key):
    return {'ssh': 'SHA256SUMS.sig', 'minisign': 'SHA256SUMS.minisig'}.get(signature_kind(key), '')


def verify_signature(key, sums_path, sig_path):
    """Raise UpdateError unless SHA256SUMS carries a valid signature by `key`."""
    kind = signature_kind(key)
    if kind == 'ssh':
        tool = shutil.which('ssh-keygen')
        if not tool:
            raise UpdateError('Нужна проверка подписи, но ssh-keygen не найден. Обновление не принято.')
        with tempfile.TemporaryDirectory() as folder:
            allowed = Path(folder) / 'allowed_signers'
            allowed.write_text(SIGNER_ID + ' ' + ' '.join(key.split()[:2]) + '\n', encoding='utf-8')
            with open(sums_path, 'rb') as data:
                out = subprocess.run([tool, '-Y', 'verify', '-f', str(allowed), '-I', SIGNER_ID, '-n', SIGNER_ID,
                                      '-s', str(sig_path)], stdin=data, capture_output=True, timeout=30)
        if out.returncode != 0:
            raise UpdateError('Подпись SHA256SUMS не подтверждена ключом из настроек. Обновление не принято.')
        return
    if kind == 'minisign':
        tool = shutil.which('minisign')
        if not tool:
            raise UpdateError('Нужна проверка подписи, но minisign не найден. Обновление не принято.')
        public = key.strip().splitlines()[-1].strip()
        out = subprocess.run([tool, '-V', '-q', '-P', public, '-m', str(sums_path), '-x', str(sig_path)],
                             capture_output=True, timeout=30)
        if out.returncode != 0:
            raise UpdateError('Подпись SHA256SUMS не подтверждена ключом из настроек. Обновление не принято.')
        return
    raise UpdateError('Ключ подписи в настройках не распознан (нужен minisign «RW…» или «ssh-ed25519 …»).')


def _bad_name(name, top):
    if not name or '\\' in name or '\x00' in name or name.startswith('/') or re.match(r'^[A-Za-z]:', name):
        return True
    parts = name.rstrip('/').split('/')
    if any(part in ('', '.', '..') for part in parts):
        return True
    return parts[0] != top


def check_zip(archive, version):
    """The entries of a release zip after the safety checks; raises UpdateError."""
    top = top_folder(version)
    infos = archive.infolist()
    if not infos or len(infos) > MAX_ENTRIES:
        raise UpdateError('Архив выпуска пуст или содержит слишком много файлов.')
    total, names = 0, set()
    for info in infos:
        key = info.filename.rstrip('/').casefold()
        if key in names:
            raise UpdateError('В архиве повторяется файл (' + info.filename[:80] + '): обновление не принято.')
        names.add(key)
        if _bad_name(info.filename, top):
            raise UpdateError('В архиве опасный путь (' + info.filename[:80] + '): обновление не принято.')
        mode = info.external_attr >> 16
        kind = stat.S_IFMT(mode)
        if stat.S_ISLNK(mode) or (kind and kind not in (stat.S_IFREG, stat.S_IFDIR)):
            raise UpdateError('В архиве ссылка или особый файл (' + info.filename[:80] + '): обновление не принято.')
        if info.flag_bits & 0x1:
            raise UpdateError('Архив зашифрован: обновление не принято.')
        total += info.file_size
        if total > MAX_UNPACKED or (info.compress_size and info.file_size > MAX_RATIO * max(info.compress_size, 1024)):
            raise UpdateError('Архив распаковывается в слишком большой объём: обновление не принято.')
    return infos


def extract(zip_path, version, destination):
    """Unpack the checked zip; the top folder's contents land in `destination`."""
    top = top_folder(version)
    with zipfile.ZipFile(zip_path) as archive:
        infos = check_zip(archive, version)
        destination.mkdir(mode=0o700)
        for info in infos:
            relative = info.filename.rstrip('/').split('/')[1:]
            if not relative:
                continue
            target = destination.joinpath(*relative)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = 0o755 if (info.external_attr >> 16) & 0o111 else 0o644
            written = 0
            with archive.open(info) as source, open(target, 'xb') as out:
                for block in iter(lambda: source.read(1 << 20), b''):
                    written += len(block)
                    if written > info.file_size:
                        raise UpdateError('Размер файла в архиве не совпал с заявленным: обновление не принято.')
                    out.write(block)
            os.chmod(target, mode)
    package = destination / 'host' / 'src' / 'host'
    if not (destination / 'app' / 'launch.py').is_file() or not (destination / 'host' / 'pyproject.toml').is_file():
        raise UpdateError('В архиве нет app/launch.py или host/: это не пакет [unicore].')
    if applier.read_version(package) != version:
        raise UpdateError('Версия внутри архива не совпадает с выпуском ' + display(version) + '.')
    if not (package / '_bundled' / 'unicore' / 'update_apply.py').is_file():
        raise UpdateError('В архиве нет программы переключения версии.')


def stage(release, root, settings, token, *, progress=None):
    """Download, verify and unpack `release` into ROOT/.updates/<version>. Returns the staged folder."""
    if root is None:
        raise UpdateError('Эта копия запущена не из папки пакета [unicore]: скачивать обновление некуда.')
    version = release.version
    name = zip_name(version)
    package, sums = release.asset(name), release.asset('SHA256SUMS')
    if package is None or sums is None:
        raise UpdateError('В выпуске ' + release.tag + ' нет ' + name + ' и SHA256SUMS: такой выпуск не принимается.')
    if package['size'] > MAX_ZIP:
        raise UpdateError('Архив выпуска слишком большой.')
    signing = settings.get('signing_key', '')
    sig_name = signature_asset(signing) if signing else ''
    if signing and (not sig_name or release.asset(sig_name) is None):
        raise UpdateError('Настроена проверка подписи, а в выпуске нет ' + (sig_name or 'подписи') + ': обновление не принято.')
    with _lock:
        folder = applier.updates_dir(root)
        folder.mkdir(mode=0o700, exist_ok=True)
        final = folder / version
        if (final / 'VERIFIED').is_file():
            return final
        work = folder / ('.incoming-' + uuid.uuid4().hex[:10])
        work.mkdir(mode=0o700)
        try:
            if progress:
                progress('скачиваю ' + name)
            sums_path, zip_path = work / 'SHA256SUMS', work / name
            with open(sums_path, 'wb') as out:
                fetch(sums['url'], token, accept='application/octet-stream', cap=MAX_SUMS, what='SHA256SUMS', sink=out)
            if sig_name:
                with open(work / sig_name, 'wb') as out:
                    fetch(release.asset(sig_name)['url'], token, accept='application/octet-stream', cap=MAX_SIG,
                          what=sig_name, sink=out)
                verify_signature(signing, sums_path, work / sig_name)
            with open(zip_path, 'wb') as out:
                fetch(package['url'], token, accept='application/octet-stream', cap=MAX_ZIP, what=name, sink=out)
            expected = parse_sums(sums_path.read_text(encoding='utf-8', errors='replace')).get(name)
            if not expected:
                raise UpdateError('В SHA256SUMS нет строки для ' + name + ': обновление не принято.')
            actual = sha256_file(zip_path)
            if actual != expected:
                raise UpdateError('Контрольная сумма ' + name + ' не совпала с SHA256SUMS: файл повреждён или подменён. '
                                  'Обновление не принято.')
            if progress:
                progress('проверяю и распаковываю')
            try:
                extract(zip_path, version, work / 'tree')
            except zipfile.BadZipFile:
                raise UpdateError('Архив выпуска повреждён.') from None
            (work / 'tree' / 'VERIFIED').write_text(json.dumps(
                {'version': version, 'tag': release.tag, 'sha256': actual, 'repo': settings['repo'],
                 'signature': signature_kind(signing) or 'none', 't': int(time.time())}), encoding='utf-8')
            if (final / 'VERIFIED').is_file():
                return final                 # another session staged the same release meanwhile
            if final.exists():
                shutil.rmtree(final)         # an unverified leftover
            os.rename(work / 'tree', final)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return final


# ------------------------------------------------------------------ the flows behind /git-update

def token():
    return keystore.stored_key(TOKEN)


def check(*, root=None, auto=None, now=None, progress=None):
    """Ask GitHub; stage when the setting says so. A dict for the person's interface:
    {'status': 'none'|'available'|'staged'|'ready'|'error', 'version', 'message'}."""
    settings = load_settings()
    root = install_root() if root is None else root
    current = current_version(root)
    now = time.time() if now is None else now
    auto = settings['auto'] if auto is None else auto
    try:
        release = latest_release(settings, token())
    except UpdateError as exc:
        save_state(checked=int(now), error=str(exc))
        message = str(exc)
        if needs_token(message):
            message += ' Репозиторий закрытый или не найден: нужен ключ GitHub — /update спросит его один раз.'
        return {'status': 'error', 'version': '', 'message': message}
    if release is None or not newer(release.version, current):
        save_state(checked=int(now), error='', latest=release.version if release else '')
        return {'status': 'none', 'version': release.version if release else '',
                'message': 'Установлена последняя версия ' + display(current) + '.' if release else
                           'В репозитории пока нет выпусков.'}
    save_state(checked=int(now), error='', latest=release.version)
    if auto == 'notify' or root is None:
        return {'status': 'available', 'version': release.version,
                'message': 'Вышла ' + display(release.version) + ' (у вас ' + display(current) + ').'}
    try:
        stage(release, root, settings, token(), progress=progress)
    except (UpdateError, OSError) as exc:
        message = str(exc) if isinstance(exc, UpdateError) else 'не удалось записать файлы обновления (' + type(exc).__name__ + ')'
        save_state(error=message)
        return {'status': 'error', 'version': release.version, 'message': message}
    if auto == 'apply':
        applier.mark_ready(root, 'apply', release.version)
        return {'status': 'ready', 'version': release.version,
                'message': display(release.version) + ' скачана и проверена; установится при следующем запуске.'}
    return {'status': 'staged', 'version': release.version,
            'message': display(release.version) + ' скачана и проверена. /git-update apply — установить.'}


def due(now=None):
    settings = load_settings()
    if not settings['enabled'] or not settings['repo']:
        return False
    checked = load_state().get('checked')
    now = time.time() if now is None else now
    return not isinstance(checked, (int, float)) or now - checked >= settings['every_hours'] * 3600 or now < checked


def background_check(now=None):
    """The startup check: None when nothing is due, otherwise check()'s result. Never raises."""
    try:
        root = install_root()
        current = current_version(root)
        staged = staged_version(root)
        settings = load_settings()
        if not settings['enabled']:
            return None
        if not settings.get('every_start', True) and not due(now):   # default: GitHub is asked at every start
            if staged and newer(staged, current):
                ready = applier.read_ready(root) if root is not None else None
                return {'status': 'ready' if ready else 'staged', 'version': staged,
                        'message': display(staged) + ' скачана и проверена. /git-update apply — установить.'}
            return None
        return check(root=root, now=now)
    except Exception as exc:      # noqa: BLE001 — a background check must never break the session
        return {'status': 'error', 'version': '', 'message': 'проверка обновлений не удалась (' + type(exc).__name__ + ')'}


def apply_command(root=None, *, progress=None):
    """The person agreed: make the newest verified release switch in at the next start."""
    root = install_root() if root is None else root
    if root is None:
        return False, ('Эта копия запущена не из папки пакета [unicore] (например, из исходников): обновите её '
                       'через git pull. Канал обновляет только пакет unicore-R….')
    current = current_version(root)
    staged = staged_version(root)
    if not staged or not newer(staged, current):
        result = check(root=root, auto='download', progress=progress)
        if result['status'] == 'error':
            return False, 'Обновление не подготовлено: ' + result['message']
        staged = staged_version(root)
        if not staged or not newer(staged, current):
            return False, result['message']
    applier.mark_ready(root, 'apply', staged)
    return True, restart_text(root, display(staged) + ' проверена и установится при следующем запуске')


def restart_text(root, head):
    if applier.layout(root) == 'preview':
        script = Path(__file__).resolve().with_name('update_apply.py')
        return (head + '. Эта папка — предпросмотр без лаунчера пакета: закройте [unicore] и выполните\n  '
                + str(Path(root) / 'env' / 'bin' / 'python') + ' -I ' + str(script) + ' --root ' + str(root))
    return head + ': закройте [unicore] (/quit) и запустите снова — файлы заменит лаунчер до старта.'


def rollback_command(root=None):
    root = install_root() if root is None else root
    if root is None:
        return False, 'Эта копия запущена не из папки пакета [unicore]: откатывать нечего.'
    previous = applier.updates_dir(root) / applier.PREVIOUS
    if not previous.is_dir():
        return False, 'Предыдущей версии нет: откат возможен после первого обновления.'
    try:
        label = (previous / 'LABEL').read_text(encoding='utf-8').strip()
    except OSError:
        label = 'предыдущая версия'
    applier.mark_ready(root, 'rollback')
    return True, restart_text(root, 'Откат на ' + label + ' подготовлен')


def configure(repo, channel, new_token=None, *, drop_token=False):
    """Save the channel. new_token: a token to store in the OS key store ('' or None: keep the saved one)."""
    repo, channel = parse_repo(repo), parse_channel(channel)
    where = ''
    if drop_token:
        _forget_token()
    elif new_token:
        new_token = new_token.strip()
        if not keystore.valid_key(new_token):
            raise UpdateError('Токен: одна строка без пробелов (github_pat_… или ghp_…).')
        where = keystore.store_key(TOKEN, new_token)
        if not where:
            raise UpdateError('Не удалось сохранить токен в хранилище ключей; настройки не изменены.')
    save_settings(repo=repo, channel=channel, enabled=True)
    save_state(checked=0, error='', latest='')
    return where


def _forget_token():
    """Remove the saved token from every store keystore may have used."""
    keystore.delete_key(TOKEN)


def needs_token(message):
    """True when GitHub refused or hid the repository and no token is saved: a private repository needs the key."""
    text = str(message or '')
    return not token() and any(code in text for code in ('(404)', '(401)', '(403)'))


def token_where():
    if not token():
        return 'нет'
    return 'есть (' + keystore.where_text(TOKEN)[2:] + ')'


def trust_text(settings):
    if settings.get('signing_key'):
        return ('Проверка: SHA-256 по SHA256SUMS и подпись SHA256SUMS ключом из настроек (' +
                signature_kind(settings['signing_key']) + ') — подлинность автора выпуска.')
    return ('Проверка: SHA-256 архива по SHA256SUMS выпуска, оба по HTTPS с GitHub. Это целостность того, что отдаёт '
            'GitHub для репозитория, а не подлинность автора: подпись не настроена.')


def status_text():
    settings, state = load_settings(), load_state()
    root = install_root()
    current = current_version(root)
    lines = ['Обновления · канал GitHub' + ('' if settings['enabled'] else ' · ВЫКЛЮЧЕНЫ (/git-update on)')]
    if not settings['repo']:
        lines.append('Канал не настроен: /git-update setup — репозиторий, ветка или выпуски, токен.')
    else:
        lines.append('Репозиторий: ' + settings['repo'] + ' · канал: ' + channel_label(settings['channel']))
        lines.append('Токен: ' + token_where())
    where = {'package': 'пакет', 'preview': 'предпросмотр (env/)'}.get(applier.layout(root) if root else '', '')
    lines.append('Установлено: ' + display(current) + (' · ' + where + ' ' + str(root) if root else
                                                      ' · не из пакета: обновление через git pull'))
    checked = state.get('checked')
    if isinstance(checked, (int, float)) and checked > 0:
        line = 'Проверено: ' + time.strftime('%d.%m %H:%M', time.localtime(checked))
        latest = state.get('latest') or ''
        if state.get('error'):
            line += ' · ошибка: ' + str(state['error'])
        elif latest and newer(latest, current):
            line += ' · доступна ' + display(latest)
        elif latest:
            line += ' · новее нет (последняя ' + display(latest) + ')'
        lines.append(line)
    else:
        lines.append('Проверено: ещё нет · ' + ('при каждом запуске' if settings.get('every_start', True)
                                                 else 'каждые ' + str(settings['every_hours']) + ' ч при запуске'))
    staged = staged_version(root)
    if staged and newer(staged, current):
        ready = applier.read_ready(root)
        lines.append('Скачана и проверена: ' + display(staged) +
                     (' · установится при следующем запуске' if ready and ready['action'] == 'apply' else ' · /git-update apply'))
    if root is not None and applier.read_ready(root) and applier.read_ready(root)['action'] == 'rollback':
        lines.append('Откат подготовлен: выполнится при следующем запуске.')
    if root is not None and (applier.updates_dir(root) / applier.PREVIOUS).is_dir():
        lines.append('Предыдущая версия сохранена: /git-update rollback')
    lines.append('Сам: ' + AUTO_LABELS[settings['auto']] + ' (/git-update auto download|notify|apply)')
    lines.append(trust_text(settings))
    lines.append('/check-update — проверить сейчас · /update — установить · /git-update setup · rollback · off · on')
    return '\n'.join(lines)


def simple_command(arguments, *, progress=None):
    """Every sub-command except setup (interactive): (ok, text)."""
    words = arguments.split()
    head = words[0] if words else ''
    if head in ('', 'status'):
        return True, status_text()
    if head == 'check' and len(words) == 1:
        result = check(progress=progress)
        return result['status'] != 'error', result['message']
    if head == 'apply' and len(words) == 1:
        return apply_command(progress=progress)
    if head == 'rollback' and len(words) == 1:
        return rollback_command()
    if head in ('off', 'on') and len(words) == 1:
        save_settings(enabled=head == 'on')
        return True, ('Проверка обновлений включена: при каждом запуске [unicore] и по /check-update.'
                      if head == 'on' else 'Проверка обновлений выключена: GitHub не спрашивается. /git-update check — вручную.')
    if head == 'auto' and len(words) == 2 and words[1] in AUTO:
        save_settings(auto=words[1])
        return True, 'Сам: ' + AUTO_LABELS[words[1]] + '.'
    if head == 'every' and len(words) == 2 and re.fullmatch(r'\d{1,3}h?', words[1]):
        hours = save_settings(every_hours=int(words[1].rstrip('h')), every_start=False)['every_hours']
        return True, 'Проверка не чаще раза в ' + str(hours) + ' ч (а не при каждом запуске; /git-update every start — вернуть).'
    if head == 'every' and len(words) == 2 and words[1] == 'start':
        save_settings(every_start=True)
        return True, 'Проверка обновлений при каждом запуске [unicore].'
    if head == 'unsign' and len(words) == 1:
        save_settings(signing_key='')
        return True, 'Ключ подписи убран: проверяется только SHA-256.'
    if head == 'sign' and len(words) >= 2:
        key = ' '.join(words[1:])
        if signature_kind(key) in ('', 'unknown'):
            return False, 'Ключ подписи: minisign «RW…» или «ssh-ed25519 AAAA…».'
        save_settings(signing_key=key)
        return True, 'Ключ подписи сохранён: выпуск без верной подписи SHA256SUMS не примется.'
    return False, ('/git-update — состояние · setup — настроить · check — проверить · apply — установить · '
                   'rollback — вернуть прежнюю · off/on · auto download|notify|apply · every 6 · sign КЛЮЧ · unsign')
