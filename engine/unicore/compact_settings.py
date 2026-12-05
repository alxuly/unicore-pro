""
import json
import os
from pathlib import Path
import re
import tempfile
import threading

DEFAULT_THRESHOLD = 70      # R4.3.41: earlier, long contexts lose details (with the memory reminder, memory.anchor_view)
MIN_THRESHOLD, MAX_THRESHOLD = 50, 95
DEFAULT_KEEP_TURNS = 2
MAX_KEEP_TURNS = 8
STATE_FILE = 'compaction.json'
SOURCES = {'flag': 'флаг --compact-at', 'state': 'команда /autocompact', 'profile': 'profile.json', 'default': 'по умолчанию'}


class CompactSettingError(ValueError):
    pass


def parse_threshold(value):
    """'70', '70%', 70 -> 70; 'off' -> None. Anything else is refused with the allowed range."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise CompactSettingError('Порог: число от {} до {} или off.'.format(MIN_THRESHOLD, MAX_THRESHOLD))
    if isinstance(value, int):
        number = value
    else:
        text = str(value).strip().lower()
        if text in ('off', 'выкл', 'нет', 'none'):
            return None
        match = re.fullmatch(r'(\d{1,3})\s*%?', text)
        if not match:
            raise CompactSettingError('Порог: число от {} до {} (можно с %) или off.'.format(MIN_THRESHOLD, MAX_THRESHOLD))
        number = int(match.group(1))
    if not MIN_THRESHOLD <= number <= MAX_THRESHOLD:
        raise CompactSettingError('Порог должен быть от {}% до {}% окна или off.'.format(MIN_THRESHOLD, MAX_THRESHOLD))
    return number


def parse_keep(value):
    if isinstance(value, bool):
        raise CompactSettingError('Сохранять целиком: от 1 до {} последних запросов.'.format(MAX_KEEP_TURNS))
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise CompactSettingError('Сохранять целиком: от 1 до {} последних запросов.'.format(MAX_KEEP_TURNS)) from None
    if not 1 <= number <= MAX_KEEP_TURNS:
        raise CompactSettingError('Сохранять целиком: от 1 до {} последних запросов.'.format(MAX_KEEP_TURNS))
    return number


def cli_threshold(value):
    """argparse type for --compact-at."""
    import argparse
    try:
        return 'off' if parse_threshold(value) is None else parse_threshold(value)
    except CompactSettingError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _read_json(path, limit=65536):
    try:
        path = Path(path)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return {}
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {}


class CompactionSettings:
    """Resolved threshold and how many latest person turns stay verbatim. Thread-safe."""

    def __init__(self, *, state_dir=None, profile_path=None, flag=None):
        self._lock = threading.Lock()
        self.state_path = Path(state_dir) / STATE_FILE if state_dir is not None else None
        profile = _read_json(profile_path) if profile_path is not None else {}
        saved = _read_json(self.state_path) if self.state_path is not None else {}
        self.threshold, self.source = DEFAULT_THRESHOLD, 'default'
        for source, raw in (('profile', profile.get('compact_at', ...)), ('state', saved.get('threshold', ...))):
            if raw is ...:
                continue
            try:
                self.threshold, self.source = parse_threshold(raw), source
            except CompactSettingError:
                pass        # a broken stored value never disables the default silently
        if flag is not None:
            self.threshold, self.source = parse_threshold(flag), 'flag'
        self.keep_turns = DEFAULT_KEEP_TURNS
        for raw in (profile.get('compact_keep_turns', ...), saved.get('keep_turns', ...)):
            if raw is not ...:
                try:
                    self.keep_turns = parse_keep(raw)
                except CompactSettingError:
                    pass

    def describe_threshold(self):
        return 'выключено (только вручную: /compact)' if self.threshold is None else str(self.threshold) + '% окна'

    def set_threshold(self, value):
        with self._lock:
            self.threshold, self.source = parse_threshold(value), 'state'
            self._save()
            return self.threshold

    def set_keep(self, value):
        with self._lock:
            self.keep_turns = parse_keep(value)
            self._save()
            return self.keep_turns

    def _save(self):
        """Atomic private write; the choice applies to later sessions of this state directory too."""
        if self.state_path is None:
            return
        data = {'schema_version': 1, 'threshold': 'off' if self.threshold is None else self.threshold,
                'keep_turns': self.keep_turns}
        directory = self.state_path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.state_path.is_symlink():
            raise CompactSettingError('Файл настроек сжатия не может быть ссылкой.')
        descriptor, temporary = tempfile.mkstemp(prefix='.' + STATE_FILE + '-', dir=str(directory))
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump(data, stream)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
            temporary = None
        finally:
            if temporary is not None:
                os.unlink(temporary)
