"""Images attached to a message: `/image path [text]`, an image path typed or dragged into the message, or
`unicore run --image PATH`.

- Only PNG, JPEG, WebP and GIF files up to 5 MB, at most 4 per message; the type is read from the bytes, not
  from the name. A path inside the message is taken only when it names an existing image file inside the
  project (an explicit /image or --image may point anywhere the person can read).
- The model gets OpenAI-style content parts ({"type": "image_url", "image_url": {"url": "data:..."}}) only when
  the profile says it can see: `"vision": true|false` in profile.json, otherwise by the model name
  (-vl, vision, gpt-4o, gpt-5, gpt-6, gemini, claude). Otherwise the message is refused with the reason.
- The history keeps a short placeholder line; the image bytes live in memory for the requests of that one
  message (turn_extras.py) and are never written to the session store.
- The context budget counts each image as up to 16384 tokens (28-pixel patches from its real size, at least
  1024), times the measured bytes-per-token factor.
"""
from dataclasses import dataclass, field
import base64
import json
import math
import os
from pathlib import Path
import re
import secrets
import struct

SUFFIXES = ('.png', '.jpg', '.jpeg', '.webp', '.gif')
MAX_BYTES = 5 * 1024 * 1024
MAX_IMAGES = 4
MIN_TOKENS, MAX_TOKENS, PATCH = 1024, 16384, 28
VISION_NAMES = ('-vl', 'vision', 'gpt-4o', 'gpt-5', 'gpt-6', 'gemini', 'claude')
DEFAULT_TEXT = 'Посмотри на изображение.'


class ImageError(ValueError):
    pass


def sniff(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def dimensions(data, mime):
    """(width, height) from the header, or None."""
    try:
        if mime == 'image/png' and data[12:16] == b'IHDR':
            return struct.unpack('>II', data[16:24])
        if mime == 'image/gif':
            return struct.unpack('<HH', data[6:10])
        if mime == 'image/webp':
            kind = data[12:16]
            if kind == b'VP8X':
                return (int.from_bytes(data[24:27], 'little') + 1, int.from_bytes(data[27:30], 'little') + 1)
            if kind == b'VP8L':
                bits = int.from_bytes(data[21:25], 'little')
                return ((bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1)
            if kind == b'VP8 ':
                width, height = struct.unpack('<HH', data[26:30])
                return (width & 0x3fff, height & 0x3fff)
        if mime == 'image/jpeg':
            index = 2
            while index + 9 < len(data):
                if data[index] != 0xff:
                    index += 1
                    continue
                marker = data[index + 1]
                if marker in (0xd8, 0x01) or 0xd0 <= marker <= 0xd7:
                    index += 2
                    continue
                length = struct.unpack('>H', data[index + 2:index + 4])[0]
                if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
                    height, width = struct.unpack('>HH', data[index + 5:index + 9])
                    return (width, height)
                index += 2 + length
    except (struct.error, IndexError, ValueError):
        return None
    return None


@dataclass(frozen=True)
class Image:
    name: str
    mime: str
    data: bytes = field(repr=False)
    size: tuple = None

    def tokens(self):
        if not self.size or not all(isinstance(v, int) and v > 0 for v in self.size):
            return MAX_TOKENS
        width, height = self.size
        return max(MIN_TOKENS, min(MAX_TOKENS, math.ceil(width / PATCH) * math.ceil(height / PATCH)))

    def data_url(self):
        return 'data:' + self.mime + ';base64,' + base64.b64encode(self.data).decode('ascii')

    def part(self):
        return {'type': 'image_url', 'image_url': {'url': self.data_url()}}

    def describe(self):
        size = ('%d×%d, ' % self.size) if self.size else ''
        return '%s (%s, %s%d KB)' % (self.name, self.mime, size, max(1, len(self.data) // 1024))


def _display_name(path):
    name = Path(path).name
    return ''.join(c for c in name if c.isprintable())[:80] or 'image'


def load(path):
    """Image from an explicit path; ImageError (Russian) when it cannot be attached."""
    path = Path(os.path.expanduser(str(path)))
    name = _display_name(path)
    try:
        if not path.is_file():
            raise ImageError('Изображение не найдено: ' + name)
        size = path.stat().st_size
        if size > MAX_BYTES:
            raise ImageError('Изображение %s больше 5 МБ (%.1f МБ): уменьшите его.' % (name, size / 1048576))
        with open(path, 'rb') as stream:
            data = stream.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ImageError('Не удалось прочитать ' + name + ': ' + (exc.strerror or type(exc).__name__)) from None
    if len(data) > MAX_BYTES:
        raise ImageError('Изображение ' + name + ' больше 5 МБ: уменьшите его.')
    mime = sniff(data)
    if mime is None:
        raise ImageError('Файл ' + name + ' не похож на PNG, JPEG, WebP или GIF.')
    return Image(name, mime, data, dimensions(data, mime))


def vision_supported(model, profile_path=None):
    """(supported, reason in Russian). An explicit "vision" in the profile file wins over the model name."""
    explicit = None
    if profile_path is not None:
        try:
            with open(profile_path, 'rb') as stream:
                values = json.loads(stream.read(65537).decode('utf-8'))
            if isinstance(values, dict) and values.get('model') == model and type(values.get('vision')) is bool:
                explicit = values['vision']
        except (OSError, ValueError, UnicodeError):
            explicit = None
    if explicit is True:
        return True, ''
    if explicit is False:
        return False, 'в профиле модели указано "vision": false'
    lowered = str(model).lower()
    if any(part in lowered for part in VISION_NAMES):
        return True, ''
    return False, ('по имени модели не видно, что она понимает изображения (нужно -vl, vision, gpt-4o, gemini '
                   'или claude). Если модель умеет, добавьте "vision": true в profile.json')


def refusal(model, reason):
    return ('Изображение не отправлено: модель «' + ''.join(c for c in str(model) if c.isprintable())[:80]
            + '» не принимает изображения — ' + reason + '. Текст остался в поле ввода.')


_TOKEN = re.compile(r"'([^'\n]+)'|\"([^\"\n]+)\"|((?:\\.|[^\s'\"])+)")


def _tokens(text):
    for match in _TOKEN.finditer(text):
        quoted = match.group(1) or match.group(2)
        raw = quoted if quoted is not None else re.sub(r'\\(.)', r'\1', match.group(3))
        yield raw


def _candidate(token):
    value = token.strip().rstrip('.,;:!?)')
    if value.startswith('file://'):
        value = value[len('file://'):]
    return value if value.lower().endswith(SUFFIXES) else None


def find_paths(text, project):
    """(paths inside the project that name existing files, names of image paths outside it). Conservative:
    only tokens that end with an image suffix and resolve to a regular file."""
    inside, outside = [], []
    root = Path(project).resolve()
    for token in _tokens(text or ''):
        value = _candidate(token)
        if value is None or len(value) > 4096:
            continue
        path = Path(os.path.expanduser(value))
        path = path if path.is_absolute() else root / path
        try:
            resolved = path.resolve()
            if not resolved.is_file():
                continue
        except OSError:
            continue
        if resolved == root or root in resolved.parents:
            if resolved not in inside:
                inside.append(resolved)
        else:
            outside.append(_display_name(resolved))
    return inside, outside


def placeholder(images, token):
    """The line kept in the history (model-facing, English)."""
    return ('\n\n[images attached to this message (' + token + '): ' + '; '.join(image.describe() for image in images)
            + '. The image data is sent only with this message; later requests keep this note only.]')


def new_token():
    return 'img-' + secrets.token_hex(4)


def chip(images):
    return ''.join('  🖼 ' + image.name for image in images)


def split_command(arguments):
    """'/image path rest' → (path, rest); quotes and backslash-escaped spaces are understood."""
    match = _TOKEN.match(arguments.strip())
    if match is None:
        return None, ''
    quoted = match.group(1) or match.group(2)
    path = quoted if quoted is not None else re.sub(r'\\(.)', r'\1', match.group(3))
    return path, arguments.strip()[match.end():].strip()


# ---------------------------------------------------------------------- the full-screen interface's side

def image_command(tui, arguments):
    """`/image path [text]`: attach and send like a typed message (submit() does every usual check)."""
    path, rest = split_command(arguments or '')
    if not path:
        tui.notice('/image ПУТЬ [текст] — прикрепить PNG, JPEG, WebP или GIF до 5 МБ к сообщению.')
        return False
    resolved = Path(os.path.expanduser(path))
    if not resolved.is_absolute():
        resolved = Path(tui.project) / resolved
    try:
        image = load(resolved)
    except ImageError as exc:
        tui.notice(str(exc))
        return False
    supported, reason = vision_supported(getattr(tui, 'model', ''), getattr(tui, 'config_path', None))
    if not supported and callable(getattr(tui, 'ask_questions', None)) and getattr(tui, 'agent', None) is not None:
        return offer_as_file(tui, image, rest, reason)
    tui._images_next = [image]
    try:
        return tui.submit(rest or DEFAULT_TEXT)
    finally:
        tui.__dict__.pop('_images_next', None)


AS_FILE, CANCEL = 'Отправить как файл', 'Отменить отправку'


def offer_as_file(tui, image, text, reason):
    """A model that does not see pictures: the same choice as in unicore pro — send the picture as a file in the
    project (the agent can still read its name, size and use it in code) or not send at all."""
    import threading
    model = ''.join(c for c in str(getattr(tui, 'model', '')) if c.isprintable())[:60]

    def ask():
        answers = tui.ask_questions([{'question': 'Модель «%s» не видит изображения (%s). Что сделать с %s?' % (model, reason, image.name),
                                      'header': 'Изображение', 'options': [AS_FILE, CANCEL], 'multiple': False}])
        chosen = ((answers or [None])[0] or {}).get('chosen') or []
        if AS_FILE not in chosen:
            tui._dispatch(lambda: tui.notice('Изображение не отправлено.'))
            return

        def send():
            from . import attachments
            try:
                item = attachments.save(tui.project, image.name, image.data)
            except ValueError as exc:
                tui.notice('Не удалось сохранить файл: ' + str(exc)); return
            tui.submit(attachments.message_text(text or DEFAULT_TEXT, [item], True))
        tui._dispatch(send)
    threading.Thread(target=ask, name='unicore-image-choice', daemon=True).start()
    return True


def for_submit(tui, value):
    """Images for the message being sent: an explicit /image plus image paths inside the project found in the
    text. Returns (images, notice-or-None); raises ImageError to refuse sending (explicit /image only: a path
    merely mentioned in the text never blocks the message, it is then sent as text with a notice)."""
    explicit = list(tui.__dict__.pop('_images_next', None) or [])
    if tui.__dict__.pop('_images_attached', False):
        # unicore pro's attachments (attachments.py): the window already decided — pictures as images or as files;
        # their paths in the text are a list for the agent, not more pictures to attach
        if not explicit:
            return [], None
        found, outside = [], []
    else:
        found, outside = find_paths(value, tui.project)
    notices, detected = [], []
    for path in found:
        if len(explicit) + len(detected) >= MAX_IMAGES:
            notices.append('Прикреплено не больше %d изображений.' % MAX_IMAGES)
            break
        try:
            detected.append(load(path))
        except ImageError as exc:
            notices.append(str(exc) + ' Сообщение отправлено без него.')
    if outside and not explicit and not detected:
        notices.append('Путь к изображению вне проекта не прикрепляется сам: ' + ', '.join(outside[:3])
                       + '. Чтобы отправить его модели, используйте /image ПУТЬ.')
    images = explicit + detected
    if images:
        supported, reason = vision_supported(getattr(tui, 'model', ''), getattr(tui, 'config_path', None))
        extras = getattr(getattr(tui, 'agent', None), 'request_extras', None)
        available = extras is not None and callable(getattr(extras, 'stage_images', None))
        if explicit and not supported:
            raise ImageError(refusal(getattr(tui, 'model', ''), reason))
        if explicit and not available:
            raise ImageError('Изображения недоступны в этом запуске (Office или управляемая копия). Текст остался в поле ввода.')
        if not supported or not available:
            notices.append('Изображение в тексте не прикреплено: ' + (reason if not supported else
                           'изображения недоступны в этом запуске') + '. Сообщение отправлено как текст.')
            images = explicit
    return images, (' '.join(notices) or None)
