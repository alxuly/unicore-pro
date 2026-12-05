""
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

UPDATES = '.updates'
READY = 'READY'
JOURNAL = 'JOURNAL'
PREVIOUS = 'previous'
COMPONENTS = ('host', 'app', 'mac', 'linux', 'windows', 'START.cmd', 'README.md', 'docs')
KEEP_IN_APP = ('profile.json',)
VERSION_RE = re.compile(r'\d{1,4}(?:\.\d{1,4}){1,3}')
PATCH_RE = re.compile(r'patch-\d{8}-\d{6}(?:-\d{1,3})?')
RESULT_APPLIED, RESULT_NOTHING, RESULT_FAILED = 0, 3, 1


class ApplyError(Exception):
    pass


def version_file(package_dir):
    ""
    return Path(package_dir) / 'VERSION'


def read_version(package_dir):
    try:
        text = version_file(package_dir).read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''
    return text if VERSION_RE.fullmatch(text) else ''


def preview_package(root):
    ""
    env = Path(root) / 'env'
    if not (env / 'pyvenv.cfg').is_file():
        return None
    found = sorted((env / 'lib').glob('python3.*/site-packages/host'))
    return found[-1] if found and found[-1].is_dir() else None


def layout(root):
    """'package', 'preview' or '' for a folder this module cannot switch."""
    root = Path(root)
    if (root / 'app' / 'launch.py').is_file() and (root / 'host' / 'pyproject.toml').is_file():
        return 'package'
    if preview_package(root) is not None:
        return 'preview'
    return ''


def installed_version(root):
    kind = layout(root)
    if kind == 'package':
        return read_version(Path(root) / 'host' / 'src' / 'host')
    if kind == 'preview':
        return read_version(preview_package(root))
    return ''


def find_root(module_file):
    ""
    forced = os.environ.get('UNICORE_UPDATE_ROOT', '').strip()
    if forced:
        return Path(forced).expanduser().resolve() if layout(forced) else None
    here = Path(module_file).resolve()
    parents = here.parents
    if len(parents) > 5 and layout(parents[5]) == 'package':
        return parents[5]
    if len(parents) > 7 and layout(parents[7]) == 'preview':
        return parents[7]
    return None


def updates_dir(root):
    return Path(root) / UPDATES


def read_ready(root):
    try:
        data = json.loads((updates_dir(root) / READY).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict) or data.get('action') not in ('apply', 'rollback', 'patch'):
        return None
    if data['action'] == 'apply' and not VERSION_RE.fullmatch(str(data.get('version', ''))):
        return None
    if data['action'] == 'patch' and not PATCH_RE.fullmatch(str(data.get('name', ''))):
        return None
    return data


def _write_json(path, data):
    temporary = path.with_name('.' + path.name + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


def mark_ready(root, action, version='', name=''):
    folder = updates_dir(root)
    folder.mkdir(mode=0o700, exist_ok=True)
    _write_json(folder / READY, {'action': action, 'version': version, 't': int(time.time()),
                                 **({'name': name} if name else {})})


def clear_ready(root):
    try:
        (updates_dir(root) / READY).unlink()
    except FileNotFoundError:
        pass


def _no_link(path):
    if Path(path).is_symlink():
        raise ApplyError('ссылка вместо папки: ' + str(path))


def _plan_package(root, source, keep):
    """[(from, to)] moves that put `source` in place and the replaced parts into `keep`."""
    moves = []
    for name in COMPONENTS:
        new = source / name
        if not new.exists():
            continue
        _no_link(new)
        old = root / name
        if old.exists() or old.is_symlink():
            _no_link(old)
            moves.append((old, keep / name))
        moves.append((new, old))
    return moves


def _carry(root, keep, moves):
    """The person's things inside replaced folders go back into the new ones."""
    def move(a, b):
        moves.append((a, b))
        _log_moves(root, moves)
        os.rename(a, b)
    old_host, new_host = keep / 'host', root / 'host'
    if old_host.is_dir() and new_host.is_dir():
        for entry in sorted(old_host.iterdir()):
            if entry.name.startswith('.') and not (new_host / entry.name).exists():
                move(entry, new_host / entry.name)
    old_app, new_app = keep / 'app', root / 'app'
    if old_app.is_dir() and new_app.is_dir():
        for name in KEEP_IN_APP:
            if (old_app / name).is_file():
                if (new_app / name).exists():
                    move(new_app / name, keep / ('release-' + name))
                move(old_app / name, new_app / name)


def _log_moves(root, moves):
    _write_json(updates_dir(root) / JOURNAL, {'moves': [[str(a), str(b)] for a, b in moves]})


def _undo(root, moves):
    for a, b in reversed(moves):
        if Path(b).exists() or Path(b).is_symlink():
            if Path(a).exists():
                continue  # a release file overwritten by the person's own: the latter went back already
            Path(a).parent.mkdir(parents=True, exist_ok=True)
            os.rename(b, a)


def recover(root):
    """Undo a switch that was interrupted midway. True when there was one."""
    journal = updates_dir(root) / JOURNAL
    if not journal.is_file():
        return False
    try:
        data = json.loads(journal.read_text(encoding='utf-8'))
        moves = [(Path(a), Path(b)) for a, b in data['moves']]
    except (OSError, ValueError, KeyError, TypeError):
        data, moves = {}, []
    _undo(root, moves)
    backup = data.get('copied_from') if isinstance(data, dict) else None
    if isinstance(backup, str) and Path(backup).is_dir() and Path(backup).parent == updates_dir(root):
        _restore_copy(Path(root), Path(backup))            # a switch by copying was cut off: the old files go back
        _rmtree(Path(backup))
    journal.unlink()
    return True


# --- the same switch by copying, for folders that cannot be moved (see the module text) ----------------------

def _in_use(exc):
    return isinstance(exc, PermissionError) or getattr(exc, 'errno', None) in (errno.EACCES, errno.EPERM, errno.EBUSY,
                                                                              errno.ETXTBSY)


def _kept(name, rel, other):
    ""
    first = rel.split('/', 1)[0]
    if name == 'app' and rel in KEEP_IN_APP:
        return True
    return name == 'host' and first.startswith('.') and not (other / first).exists()


def _tree(base, name='', other=None):
    ""
    found = []
    for folder, folders, files in os.walk(base):
        if other is not None and Path(folder) == Path(base):
            folders[:] = [entry for entry in folders if not _kept(name, entry, other)]
            files = [entry for entry in files if not _kept(name, entry, other) or name == 'app']
        for entry in folders + files:
            if os.path.islink(os.path.join(folder, entry)):
                raise ApplyError('ссылка внутри папки: ' + os.path.join(folder, entry))
        relative = os.path.relpath(folder, base)
        found += [entry if relative == '.' else relative.replace(os.sep, '/') + '/' + entry for entry in files]
    return found


def _copy_file(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + '.unicore-new')
    try:
        shutil.copyfile(source, temporary)
        try:
            shutil.copymode(source, temporary)
        except OSError:
            pass                                     # a Windows disk under WSL keeps no modes
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        if not _in_use(exc):
            raise
        with open(source, 'rb') as reader, open(target, 'wb') as writer:      # an open file: rewritten in place
            shutil.copyfileobj(reader, writer)


def _mirror(name, source, target, other):
    """Make root part `target` equal to `source` (a file or a folder), leaving the person's own things (_kept)."""
    if source.is_file():
        _copy_file(source, target)
        return
    wanted = _tree(source)
    for rel in wanted:
        if not _kept(name, rel, source):                  # app/profile.json is never overwritten
            _copy_file(source / rel, target / rel)
        elif not (target / rel).exists():
            _copy_file(source / rel, target / rel)        # ... unless there is none yet
    if target.is_dir():
        extra = set(_tree(target, name, other)) - set(wanted)
        for rel in sorted(extra):
            if _kept(name, rel, other):
                continue
            try:
                (target / rel).unlink()
            except OSError:
                pass                                  # an old file left behind does no harm; the new ones are in
        for folder, folders, files in os.walk(target, topdown=False):
            if not folders and not files and Path(folder) != target:
                try:
                    os.rmdir(folder)
                except OSError:
                    pass


def _backup_copy(root, source, keep):
    """Copy the parts of ROOT that `source` replaces into `keep` (the person's own things stay in ROOT)."""
    for name in COMPONENTS:
        new, old = source / name, root / name
        if not new.exists() or not (old.exists() or old.is_symlink()):
            continue
        _no_link(new)
        _no_link(old)
        if old.is_file():
            _copy_file(old, keep / name)
            continue
        (keep / name).mkdir(parents=True, exist_ok=True)
        for rel in _tree(old, name, new):
            if not _kept(name, rel, new):
                _copy_file(old / rel, keep / name / rel)


def _restore_copy(root, keep):
    for name in COMPONENTS:
        if (keep / name).exists():
            _mirror(name, keep / name, root / name, keep / name)


def _swap_by_copy(root, source, keep):
    _backup_copy(root, source, keep)
    _write_json(updates_dir(root) / JOURNAL, {'moves': [], 'copied_from': str(keep)})
    try:
        for name in COMPONENTS:
            new = source / name
            if not new.exists():
                continue
            if name == 'app' and (root / 'app').is_dir():
                for kept in KEEP_IN_APP:                     # the release's own profile.json, set aside as before
                    if (new / kept).is_file() and (root / 'app' / kept).is_file():
                        _copy_file(new / kept, keep / ('release-' + kept))
            _mirror(name, new, root / name, new)
    except BaseException:
        _restore_copy(root, keep)
        raise


def _rmtree(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _swap(root, source, label):
    """Put `source` (a staged release or previous/) in place; what it replaces becomes the new previous/."""
    root = Path(root)
    folder = updates_dir(root)
    keep = folder / '.previous-new'
    _rmtree(keep)
    keep.mkdir(mode=0o700)
    kind = layout(root)
    moves = []
    try:
        if kind == 'package':
            try:
                for a, b in _plan_package(root, source, keep):
                    moves.append((a, b))
                    _log_moves(root, moves)
                    os.rename(a, b)
                _carry(root, keep, moves)
            except OSError as exc:
                if not _in_use(exc):
                    raise
                _undo(root, moves)                           # a folder is in use: put back what moved, then copy
                moves = []
                (folder / JOURNAL).unlink(missing_ok=True)
                _rmtree(keep)
                keep.mkdir(mode=0o700)
                _swap_by_copy(root, source, keep)
        elif kind == 'preview':
            target = preview_package(root)
            new = source / 'host' / 'src' / 'host' if (source / 'host' / 'src').is_dir() else source / 'host-package'
            if not new.is_dir():
                raise ApplyError('в обновлении нет пакета host')
            _no_link(new)
            for a, b in ((target, keep / 'host-package'), (new, target)):
                moves.append((a, b))
                _log_moves(root, moves)
                os.rename(a, b)
        else:
            raise ApplyError('папка установки не распознана')
        (keep / 'LABEL').write_text(label + '\n', encoding='utf-8')
    except BaseException:
        _undo(root, moves)
        (folder / JOURNAL).unlink(missing_ok=True)
        _rmtree(keep)
        raise
    old = folder / PREVIOUS
    trash = folder / '.previous-old'
    _rmtree(trash)
    if old.exists():
        os.rename(old, trash)
    os.rename(keep, old)
    (folder / JOURNAL).unlink(missing_ok=True)
    _rmtree(trash)


def apply_ready(root):
    """(code, message) after doing what READY asks. The message is for the person, in Russian."""
    root = Path(root)
    folder = updates_dir(root)
    if recover(root):
        clear_ready(root)
        return RESULT_FAILED, 'прошлое переключение версии прервалось — прежние файлы возвращены'
    ready = read_ready(root)
    if ready is None:
        if (folder / READY).exists():
            clear_ready(root)
            return RESULT_FAILED, 'отметка обновления повреждена — ничего не изменено'
        return RESULT_NOTHING, ''
    before = installed_version(root)
    try:
        if ready['action'] == 'rollback':
            previous = folder / PREVIOUS
            if not previous.is_dir():
                raise ApplyError('предыдущей версии нет')
            try:
                label = (previous / 'LABEL').read_text(encoding='utf-8').strip()
            except OSError:
                label = ''
            patched = 'самоулучшения' in label
            _swap(root, previous, 'R' + (before or '?') + (' с самоулучшением' if patched else ''))
            clear_ready(root)
            if patched:
                return RESULT_APPLIED, 'возвращён код ' + label + ' (вернуть самоулучшение обратно: /git-update rollback)'
            return RESULT_APPLIED, 'возвращена предыдущая версия R' + (installed_version(root) or '?') + \
                ' (вместо R' + (before or '?') + '; вернуть обратно: /git-update rollback)'
        if ready['action'] == 'patch':
            return _apply_patch(root, folder / ready['name'], before)
        version = ready['version']
        staged = folder / version
        if not staged.is_dir() or not (staged / 'VERIFIED').is_file():
            raise ApplyError('проверенная копия R' + version + ' не найдена')
        if read_version(staged / 'host' / 'src' / 'host') != version:
            raise ApplyError('версия в копии не совпадает с R' + version)
        _swap(root, staged, 'R' + (before or '?'))
        _rmtree(staged)
        clear_ready(root)
        return RESULT_APPLIED, 'установлена R' + version + ' (было R' + (before or '?') + \
            '; вернуть прежнюю: /git-update rollback). Ваши данные, ключи и настройки не тронуты'
    except (OSError, ApplyError) as exc:
        clear_ready(root)
        reason = str(exc) if isinstance(exc, ApplyError) else 'ошибка файловой системы (' + type(exc).__name__ + ')'
        return RESULT_FAILED, 'обновление не применено: ' + reason + '; установленная версия не изменилась'


def _apply_patch(root, staged, before):
    """Switch in a tested self-patch copy (self_patch.py); the replaced files become previous/ like an update."""
    try:
        verified = json.loads((staged / 'VERIFIED').read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        verified = None
    if not isinstance(verified, dict) or verified.get('kind') != 'selfpatch' or verified.get('id') != staged.name:
        raise ApplyError('проверенная копия самоулучшения не найдена')
    if verified.get('base_version') != before:
        raise ApplyError('самоулучшение готовилось для R' + str(verified.get('base_version')) + ', а установлена R' +
                         (before or '?'))
    summary = ' '.join(str(verified.get('summary', '')).split())[:120]
    _swap(root, staged, 'R' + (before or '?') + ' до самоулучшения ' + staged.name)
    _rmtree(staged)
    clear_ready(root)
    return RESULT_APPLIED, 'применено самоулучшение кода ' + staged.name + (' (' + summary + ')' if summary else '') + \
        '; вернуть прежний код: /self patch rollback'


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) not in (2, 3) or argv[0] != '--root' or (len(argv) == 3 and argv[2] != '--rollback'):
        print('usage: update_apply.py --root ROOT [--rollback]', file=sys.stderr)
        return 2
    root = Path(argv[1]).expanduser().resolve()
    if not layout(root):
        return RESULT_NOTHING
    if len(argv) == 3:
        if not (updates_dir(root) / PREVIOUS).is_dir():
            print('unicore: предыдущей версии нет — откатывать нечего.', file=sys.stderr)
            return RESULT_FAILED
        mark_ready(root, 'rollback')
    code, message = apply_ready(root)
    if message:
        print('unicore: ' + message + '.', file=sys.stderr)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
