""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib.util
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys

KNOWN_HOST_SHA256 = "6e0db95b7d773349ab7f36a580681d097d93525e20e4087fec4fcb74d348b053"
ROOT_FILES = {'host': 'cdddcb8391f40cddcc1be6d436b17825d5ec07ac5151ea58868377965d98ee3e', 'pyproject.toml': '03d763586d9249c6541190ea9fe070d0faacc179ea5b5194714d2a2125535b4e', 'BUILD': 'bc251190540273e08a1d23f9b5ffa2a5f3c1f172a5bef0302549d6639189bc88', 'assets/host.png': '146e86acfeb754be421d819c477ffbd8ff2d0a6d4d2e57ba1fa30b7e059bfcfa', 'assets/host.icns': '5eb33e1a8f4611a1e77b8ef10d22d67f299fbd1c66da4bf69a62debf68d81132', 'assets/host.ico': 'd1dbbf6c3495fed05afd975d358f5a6df371c2e307f35c9003fdb0855e5c9b25'}
WHEEL_FILES = {name: digest for name, digest in ROOT_FILES.items() if name.startswith("assets/")}
DEPENDENCIES = ('typer', 'rich', 'questionary', 'prompt_toolkit', 'httpx', 'tomli_w', 'PIL')
DISCLOSURE = (
    'Откроется штатный интерфейс HOST в этом терминале. После выхода вы вернётесь в [unicore].\n'
    'HOST сам управляет настройкой, профилями и сетью: при открытии он может обновить свои настройки, '
    'ярлык и кэш, предложить setup и обратиться к API подключённых аккаунтов.\n'
    'Здесь ключи не копируются, модели и pod не запускаются. Платные ресурсы требуют отдельного '
    'подтверждения внутри HOST. Переход не означает подключение модели.\n'
    'Существующие диалоги и разрешения [unicore] не передаются.'
)

@dataclass(frozen=True)
class Host:
    package: Path
    digest: str
    python: str
    python_identity: tuple
    cwd: Path | None = None
    cwd_identity: tuple = ()


def source_digest(package):
    """Bounded regular source only. Symlink/package additions fail closed."""
    package = Path(package)
    if package.is_symlink() or not package.is_dir():
        raise ValueError('Host package unavailable')
    files = []
    total = 0
    for folder, dirs, names in os.walk(package, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in ('_bundled', '__pycache__'))
        if any((Path(folder) / d).is_symlink() for d in dirs):
            raise ValueError('Symlink host package')
        for name in names:
            if not name.endswith('.py'):
                continue
            p = Path(folder) / name
            with os.fdopen(os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)), 'rb') as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
                    raise ValueError('Invalid host source')
                data = f.read(2 * 1024 * 1024 + 1)
            total += len(data)
            files.append((p.relative_to(package).as_posix(), data))
            if len(files) > 2048 or total > 32 * 1024 * 1024:
                raise ValueError('Host source exceeds limits')
    digest = hashlib.sha256()
    for name, data in sorted(files):
        digest.update(name.encode() + b'\0' + data + b'\0')
    return digest.hexdigest()


def _matches_files(root, files):
    for name, expected in files.items():
        with os.fdopen(os.open(root / name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)), 'rb') as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                return False
            if hashlib.sha256(f.read(1024 * 1024 + 1)).hexdigest() != expected:
                return False
    return True


def _bundled_package():
    here = Path(__file__).absolute()
    if here.parent.parent.name == '_bundled' and here.parent.parent.parent.name == 'host':
        return here.parent.parent.parent
    return None


def source_layout(package):
    """Validate source distribution or this client's own reviewed wheel resources.

    Pure filesystem checks: never import host startup/settings just to discover it.
    Native Rust panels are not promised by this resource contract.
    """
    if package.name != 'host':
        return False
    if package.parent.name == 'src':
        root = package.parent.parent
        assets = root / 'assets'
        if assets.is_symlink() or not assets.is_dir():
            return False
        return _matches_files(root, ROOT_FILES)
    # Never discover a foreign installed host through PATH or import search.
    if _bundled_package() != package:
        return False
    resources = package / '_resources'
    assets = resources / 'assets'
    if resources.is_symlink() or not resources.is_dir() or assets.is_symlink() or not assets.is_dir():
        return False
    return _matches_files(resources, WHEEL_FILES)


def _candidate():
    # Own bundled package, or this distribution's fixed sibling source checkout.
    own = _bundled_package()
    return own if own is not None else Path(__file__).absolute().parents[3] / 'host' / 'src' / 'host'


def _python_identity():
    p = Path(sys.executable)
    if not p.is_absolute():
        raise ValueError('Python is not absolute')
    st = p.stat()
    return str(p), (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def discover_host(project=None):
    try:
        if sys.version_info < (3, 12) or sys.platform == "win32":
            return None
        cwd = Path(project or Path.cwd()).expanduser().resolve(strict=True)
        info = cwd.stat()
        if not stat.S_ISDIR(info.st_mode):
            return None
        candidate = _candidate()
        # Reject symlinked host parents instead of following redirects.
        if any(p.is_symlink() for p in [candidate, candidate.parent, candidate.parent.parent]):
            return None
        if not source_layout(candidate):
            return None
        digest = source_digest(candidate)
        if digest != KNOWN_HOST_SHA256 or not all(importlib.util.find_spec(name) is not None for name in DEPENDENCIES):
            return None
        python, identity = _python_identity()
        return Host(candidate, digest, python, identity, cwd, (info.st_dev, info.st_ino))
    except (OSError, ValueError, ImportError, AttributeError):
        return None


def launch_host(expected):
    """Called only after fullscreen unwinds and explicit consent; inherit same TTY."""
    if sys.version_info < (3, 12):
        return 'HOST требует Python 3.12 или новее. [unicore] продолжает работать; HOST не запущен.'
    current = discover_host(expected.cwd) if isinstance(expected, Host) and expected.cwd is not None else None
    if current is None or current != expected:
        return 'HOST недоступен или изменился после просмотра. Запуск отменён.'
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return 'HOST требует интерактивный терминал. Запуск отменён.'
    if os.name == 'nt':
        return '/host из [unicore] на Windows пока недоступен: запустите HOST.cmd из папки HOST. [unicore] продолжает работать.'
    import termios
    try:
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        return 'Не удалось сохранить состояние терминала. HOST не запущен.'
    bootstrap = 'import sys, importlib.util; p=sys.argv[1]; s=importlib.util.spec_from_file_location("host",p+"/__init__.py",submodule_search_locations=[p]); m=importlib.util.module_from_spec(s); sys.modules["host"]=m; s.loader.exec_module(m); from host.cli import app; sys.argv=["host"]; app()'
    process = None
    try:
        process = subprocess.Popen([current.python, '-I', '-B', '-c', bootstrap, str(current.package)], shell=False, cwd=str(current.cwd))
        try:
            code = process.wait()
        except KeyboardInterrupt:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            return 'HOST прерван. Вы вернулись в [unicore]; модель не подключена.'
        return ('HOST закрыт.' if code == 0 else f'HOST завершился с кодом {code}.') + ' Вы вернулись в [unicore]; модель не подключена.'
    except OSError:
        return 'Не удалось открыть HOST. Вы вернулись в [unicore].'
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        try:
            termios.tcsetattr(fd, termios.TCSANOW, before)
        except (OSError, ValueError, termios.error):
            print('Не удалось восстановить режим терминала; при необходимости выполните reset.', file=sys.stderr)
