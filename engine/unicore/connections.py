""
from . import platform_compat
from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
from urllib.parse import urlsplit

from .config import ModelProfile
from .terminal_ui import clean


@dataclass(frozen=True)
class Connection:
    path: Path
    model: str
    source: str
    status: str
    selectable: bool
    endpoint_origin: str = ''
    fingerprint: str = ''


def read_profile(path):
    """Return validated profile or a content-free status; never follow links/FIFO."""
    path = Path(path).expanduser()
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return None, 'invalid'
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                return None, 'invalid'
            data = stream.read(65537)
        if len(data) > 65536:
            return None, 'invalid'
        value = json.loads(data.decode('utf-8'))
        if not isinstance(value, dict):
            return None, 'invalid'
        from .config import model_fields
        return ModelProfile(**model_fields(value)), 'configured'
    except FileNotFoundError:
        return None, 'missing'
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        return None, 'invalid'


def profile_fingerprint(profile):
    # slots is how many requests this computer sends at once, not which endpoint or model answers: it is pinned to
    # its old default here, so raising it never invalidates saved sessions or office bindings.
    value = asdict(profile)
    value['slots'] = 1
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def managed_profile(path):
    path = Path(path)
    managed_root = any(parent.name == 'host' or parent.name.startswith('host-') for parent in path.parents)
    return managed_root and (path.parent.name == 'alpha' or any(parent.name == 'office-alpha' for parent in path.parents))


def default_config():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData' / 'Local'))) / 'Unicore' / 'profile.json'
    return Path(os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')) / 'unicore' / 'profile.json'


def inventory(primary=None, project=None):
    primary = Path(primary) if primary is not None else default_config()
    candidates = [(primary, managed_profile(primary))]
    # old projects, other accounts, model registries, Office env, or router keys.
    env_profile = (os.environ.get('HOST_PROFILE') or os.environ.get('QPOD_PROFILE') or '').strip().lower()
    env_profile = ''.join(c for c in env_profile if c.isalnum() or c in '-_')[:32]
    base = Path(os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config'))
    name = 'host-' + env_profile if env_profile else 'host'
    project = Path(project or Path.cwd()).expanduser().resolve()
    key = hashlib.sha256(str(project).encode()).hexdigest()[:24]
    managed = base / name / 'alpha' / (key + '.json')
    if managed != primary:
        try:
            present = managed.exists()
        except OSError:
            present = False
        if present:
            candidates.append((managed, True))
    found, seen = [], set()
    for path, managed_hint in candidates:
        source = 'Профиль из файла'
        key = str(path.absolute())
        if key in seen:
            continue
        seen.add(key)
        profile, status = read_profile(path)
        if profile is None:
            found.append(Connection(path, '', source, status, False))
            continue
        url = urlsplit(profile.base_url)
        # No path, environment names, credentials or raw JSON in display metadata.
        origin = url.scheme + '://' + url.netloc
        found.append(Connection(path, clean(profile.model), source, status, not managed_hint, origin, profile_fingerprint(profile)))
    return found


def host_info():
    executable = shutil.which('host')
    lines = ['HOST управляет main, Office и жизненным циклом pod.',
             'Main выбирается в HOST; [unicore] использует переданный маршрут.',
             ('Локальный entry найден: ' + clean(executable) + ' (версия не проверена).') if executable else
             'Команда host не найдена в PATH. Это не проверка установки в других папках.',
             'Откройте установленный HOST, выберите main и клиент [unicore].',
             'Здесь ничего не запускается: pod, туннели, GPU и сеть не проверялись.']
    return '\n'.join(lines)


def inventory_lines(items):
    lines = ['Сохранённые профили моделей (связь с ними здесь не проверялась):']
    for item in items:
        if item.status == 'configured':
            restriction = ' · выбор здесь недоступен; связанный host-профиль' if not item.selectable else ''
            lines.append(f'{item.source} · {item.model} · сохранён, не проверен{restriction}')
        elif item.status == 'invalid':
            lines.append(item.source + ' · профиль недействителен/небезопасен для чтения; содержимое не показано.')
    if not any(item.status == 'configured' for item in items):
        lines[0] = 'Сохранённых профилей моделей нет.'
        lines.append('Подключить: /models — облако или своя модель, /host — через HOST.')
    return '\n'.join(lines)


def validate_project(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise ValueError('Укажите полный путь к существующей папке проекта.')
    try:
        from .path_case import canonical
        path = Path(value).expanduser().resolve(strict=True) if not value.strip()[1:3] in (':\\', ':/') else Path(value)
        path = canonical(path)          # one spelling per folder (path_case)
        if not path.is_dir():
            raise ValueError('Проект должен быть существующей папкой.')
        return path
    except (OSError, RuntimeError):
        raise ValueError('Папка проекта недоступна. Проверьте путь и права доступа.') from None


def recent_projects(state_dir, limit=12):
    """Read bounded root metadata only; no DB creation, profiles, history or walk."""
    import sqlite3
    import time
    from .managed_workspace import scope_for
    if scope_for(state_dir) is not None:
        raise ValueError('Обзор проектов управляемого окружения требует явного запуска HOST.')
    path = Path(state_dir).expanduser().absolute() / 'sessions.sqlite3'
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    except OSError:
        raise ValueError('Список недавних проектов недоступен.') from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 256 * 1024 * 1024 * 1024:
        raise ValueError('База недавних проектов небезопасна или слишком велика для обзора.')
    if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('Обзор базы с файлами журнала недоступен; укажите папку явно.')
    db = None
    try:
        # mode=ro may create WAL/SHM even when a clean WAL DB has no sidecars.
        # Inspect the same nofollow inode before allowing SQLite to open it.
        if not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_NONBLOCK'):
            raise ValueError('Безопасный обзор базы недоступен на этой платформе.')
        fd = os.open(path, os.O_RDONLY | platform_compat.O_NOFOLLOW | platform_compat.O_NONBLOCK)
        try:
            opened = os.fstat(fd)
            if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_size > 256 * 1024 * 1024 * 1024):
                raise ValueError('База проектов изменилась перед чтением.')
            header = os.read(fd, 100)
            if len(header) != 100 or header[:16] != b'SQLite format 3\0' or header[18:20] != b'\x01\x01':
                raise ValueError('Обзор доступен только для SQLite с обычным журналом отката, не WAL.')
        finally:
            os.close(fd)
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino) or not stat.S_ISREG(current.st_mode):
            raise ValueError('База проектов изменилась во время чтения.')
        if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError('База проектов имеет активные файлы журнала.')
        start = time.monotonic()
        ticks = [0]
        def bounded():
            ticks[0] += 1
            return ticks[0] > 200000 or time.monotonic() - start > 8
        db.set_progress_handler(bounded, 1000)
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        from .status import metadata_tables
        sessions_table, _, _ = metadata_tables(db)
        rows = db.execute('SELECT substr(root,1,4096) FROM ' + sessions_table + ' WHERE parent_id IS NULL ORDER BY updated_at DESC,id LIMIT 64').fetchall()
        result = []
        for (root,) in rows:
            if isinstance(root, str) and root not in result and len(root) < 4096 and not any(ord(c) < 32 for c in root):
                result.append(root)
                if len(result) >= max(1, min(12, limit)):
                    break
        current = path.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino) or not stat.S_ISREG(current.st_mode):
            raise ValueError('База проектов изменилась во время чтения.')
        if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError('База проектов имеет активные файлы журнала.')
        return result
    except (sqlite3.Error, OSError):
        raise ValueError('Не удалось безопасно прочитать недавние проекты. Укажите папку явно.') from None
    finally:
        if db is not None:
            db.close()
