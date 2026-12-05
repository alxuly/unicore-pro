"""Files the person attaches in unicore pro or the phone app (5.12): attach, paste, drag a file or a folder in.

- The window uploads each file (POST /api/attach?name=…, the bytes as the body); it lands in the project's
  `attachments/<date>/` so the agent can read it with its own tools (they see the project only). The folder is
  kept out of Git through .git/info/exclude — the person's repository is not touched.
- With the message the window lists what it attached: an image goes to the model as an image when the model can
  see (images.vision_supported); otherwise — and for every other file — the message carries its path, and the
  agent reads it. The window asks the person first when the model has no eyes (GET /api/vision).
- «Скачать»: GET /api/file?path=… gives a project file (attachments and what the agent made) as bytes; the desktop
  app copies it where the person chose (POST /api/file/save, this computer only).
"""
import datetime
import mimetypes
import os
from pathlib import Path
import re
import shutil

FOLDER = 'attachments'
MAX_FILE = 50 * 1024 * 1024
MAX_FILES = 400                 # one folder dragged in
MAX_DOWNLOAD = 200 * 1024 * 1024
_UNSAFE = re.compile(r'[\x00-\x1f<>:"|?*\\]')


def _safe_part(part):
    part = _UNSAFE.sub('_', part).strip().strip('.')
    return part[:120] or 'file'


def safe_relative(name):
    """A name from the window (may hold folders: «папка/под/файл.txt») as a relative path without .. or roots."""
    parts = [_safe_part(part) for part in str(name).replace('\\', '/').split('/') if part not in ('', '.', '..')]
    if not parts:
        raise ValueError('Пустое имя файла')
    if len(parts) > 12:
        parts = parts[-12:]
    return Path(*parts)


def _exclude(project):
    """attachments/ out of `git status` without editing the person's .gitignore."""
    info = Path(project) / '.git' / 'info'
    if not info.is_dir():
        return
    exclude = info / 'exclude'
    try:
        text = exclude.read_text(encoding='utf-8') if exclude.exists() else ''
        if '/' + FOLDER + '/' not in text.split('\n'):
            with open(exclude, 'a', encoding='utf-8') as stream:
                stream.write(('' if not text or text.endswith('\n') else '\n') + '/' + FOLDER + '/\n')
    except OSError:
        pass


def batch_folder(project, batch):
    """attachments/<date>/<batch>: one message's files together (a batch id from the window, or the time)."""
    stamp = datetime.datetime.now().strftime('%Y-%m-%d')
    batch = _safe_part(batch or datetime.datetime.now().strftime('%H%M%S'))
    return Path(project) / FOLDER / stamp / batch


def save(project, name, data, batch=None):
    """Store one uploaded file; the path relative to the project. Never overwrites: «a (2).txt»."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError('Нет данных файла')
    if len(data) > MAX_FILE:
        raise ValueError('Файл больше %d МБ — прикрепите его путём к файлу в проекте.' % (MAX_FILE // 1024 // 1024))
    project = Path(project).resolve()
    folder = batch_folder(project, batch)
    target = folder / safe_relative(name)
    if folder.exists() and sum(1 for _ in folder.rglob('*')) >= MAX_FILES:
        raise ValueError('Слишком много файлов в одном сообщении (до %d).' % MAX_FILES)
    target.parent.mkdir(parents=True, exist_ok=True)
    if project not in target.resolve().parents:
        raise ValueError('Недопустимое имя файла')
    stem, suffix, number = target.stem, target.suffix, 2
    while target.exists():
        target = target.with_name('%s (%d)%s' % (stem, number, suffix))
        number += 1
    with open(target, 'xb') as stream:
        stream.write(bytes(data))
    _exclude(project)
    from .images import SUFFIXES
    relative = target.relative_to(project).as_posix()
    return {'path': relative, 'name': target.name, 'size': len(data),
            'image': target.suffix.lower() in SUFFIXES, 'folder': folder.relative_to(project).as_posix()}


def resolve_inside(project, relative):
    """A path the window names, only inside the project (no .., no links out of it)."""
    project = Path(project).resolve()
    candidate = (project / str(relative).lstrip('/\\')).resolve()
    if candidate != project and project not in candidate.parents:
        raise ValueError('Файл вне проекта')
    return candidate


def read(project, relative):
    """(bytes, mime type, file name) for «Скачать»."""
    path = resolve_inside(project, relative)
    if not path.is_file():
        raise ValueError('Файла нет: ' + str(relative))
    if path.stat().st_size > MAX_DOWNLOAD:
        raise ValueError('Файл слишком большой для скачивания через окно')
    kind = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    return path.read_bytes(), kind, path.name


def save_copy(project, relative, destination):
    """The desktop app's «Скачать»: copy a project file where the person chose in the save dialog."""
    path = resolve_inside(project, relative)
    if not path.is_file():
        raise ValueError('Файла нет: ' + str(relative))
    destination = Path(os.path.expanduser(str(destination)))
    if not destination.is_absolute():
        raise ValueError('Нужен полный путь')
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, destination)
    return str(destination)


FILES_HEAD = 'Вложения (файлы в проекте, прочитай их своими инструментами):'
IMAGES_HEAD = 'Изображения (приложены к сообщению):'


def message_text(text, items, as_files):
    """The text the agent gets: the person's words plus the files it should look at (their paths). Images sent as
    images are listed too: the window shows them from these lines, also after a restart (the history keeps text)."""
    lines = [text.strip()] if text.strip() else []
    files = [item for item in items if as_files or not item.get('image')]
    pictures = [item for item in items if item.get('image') and not as_files]
    for head, group in ((IMAGES_HEAD, pictures), (FILES_HEAD, files)):
        if not group:
            continue
        listed = group[:30]
        lines += ['', head] + ['- ' + item['path'] for item in listed]
        if len(group) > len(listed):
            folders = sorted({item['path'].rsplit('/', 1)[0] for item in group if '/' in item['path']})
            lines.append('- … и ещё %d в %s' % (len(group) - len(listed), ', '.join(folders[:3])))
    return '\n'.join(lines).strip() or 'Посмотри вложения.'
