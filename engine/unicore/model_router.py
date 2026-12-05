""
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from .config import ModelProfile

STATE_FILE = 'model_route.json'
MODES = ('auto', 'fast', 'strong', 'off')
LABELS = {'fast': '⚡ быстрая', 'strong': '◆ сильная'}
BADGE_SECONDS = 6.0

_ACTION = re.compile(r'напиши|создай|сделай|исправ|почин|добав|реализ|рефактор|измени|удали|перепиши|запусти|'
                     r'установи|собери|закоммит|проверь\s+(?:код|проект|тест)|тест|модул|функци|класс|файл|проект|'
                     r'\bwrite\b|\bcreate\b|\bmake\b|\bfix\b|\badd\b|implement|refactor|\bchange\b|\bdelete\b|'
                     r'\brun\b|\bbuild\b|install|commit|\btests?\b|module|function|class\b|\bfiles?\b|project',
                     re.IGNORECASE)
_FILEISH = re.compile(r'[\w-]+\.[a-z]{1,5}\b|/[\w.-]+/|`|```|\n', re.IGNORECASE)
_TRIVIAL = re.compile(r'^[\s\d+\-*/×÷^().,=?%]+$|сколько\s+будет|что\s+такое|что\s+значит|кто\s+такой|как\s+переводится|'
                      r'переведи|определени|^\s*(?:привет|спасибо|ок|понятно)\b|what\s+is|what\'s|define|who\s+is|'
                      r'translate|how\s+much\s+is|^\s*(?:hi|hello|thanks)\b', re.IGNORECASE)
_HARD = re.compile(r'архитектур|рефактор|многопоточ|конкурентн|алгоритм|миграц|безопасн|уязвим|оптимиз|'
                   r'производительн|независим|architect|refactor|concurren|thread|algorithm|migrat|security|'
                   r'vulnerab|optimi[sz]|performance|independent', re.IGNORECASE)


def _entry(base, value):
    if isinstance(value, str):
        value = {'model': value}
    if not isinstance(value, dict) or not isinstance(value.get('model'), str) or \
            not set(value) <= {'model', 'context_window', 'max_output'}:
        return None          # another endpoint or key is not a route of this provider
    fields = {key: value[key] for key in ('model', 'context_window', 'max_output') if key in value}
    try:
        profile = replace(base, **fields)
    except (TypeError, ValueError):
        return None
    if profile.base_url != base.base_url or profile.api_key_env != base.api_key_env:
        return None
    return profile


def read_models(profile_path):
    """The optional "models" object of profile.json, or {} (never raises)."""
    try:
        with Path(profile_path).open('rb') as stream:
            data = stream.read(65537)
        values = json.loads(data.decode('utf-8')) if len(data) <= 65536 else {}
    except (OSError, ValueError, UnicodeError, TypeError):
        return {}
    models = values.get('models') if isinstance(values, dict) else None
    return models if isinstance(models, dict) else {}


def complexity(prompt):
    """'trivial', 'normal' or 'hard' from the person's own words (imported/attached text never counts)."""
    from .ultra_router import classify, typed_words
    text = typed_words(prompt).strip()
    if not text:
        return 'normal'
    if classify(text) is not None or len(text) > 1200 or _HARD.search(text):
        return 'hard'
    if len(text) <= 160 and not _FILEISH.search(text) and not _ACTION.search(text) and (
            _TRIVIAL.search(text) or (text.endswith('?') and len(text) <= 100)):
        return 'trivial'
    return 'normal'


class ModelRouter:
    def __init__(self, base, models=None, state_dir=None):
        if type(base) is not ModelProfile:
            raise ValueError('Model routing needs the session profile')
        self.base = base
        models = models if isinstance(models, dict) else {}
        self.fast = _entry(base, models.get('fast')) if 'fast' in models else None
        self.strong = _entry(base, models.get('strong')) if 'strong' in models else None
        self.path = Path(state_dir) / STATE_FILE if state_dir is not None else None
        self.mode = 'auto' if self.configured else 'off'
        saved = self._load()
        if saved in MODES and (saved == 'off' or self.configured):
            self.mode = saved
        self.level = None          # the current turn's complexity, for executors
        self.choice = None         # 'fast' | 'strong' | None
        self.shown_at = 0.0
        self._lock = threading.Lock()

    @property
    def configured(self):
        return self.fast is not None and self.strong is not None

    def _load(self):
        if self.path is None:
            return None
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        return value.get('mode') if isinstance(value, dict) else None

    def _save(self):
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.' + STATE_FILE + '-', dir=str(self.path.parent))
        try:
            with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                json.dump({'mode': self.mode}, stream)
            os.replace(temporary, self.path)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError('/route auto · fast · strong · off')
        if mode != 'off' and not self.configured:
            raise ValueError('Маршрутизация не настроена: в profile.json нужен "models": {"fast": "…", "strong": "…"} '
                             '(модели того же провайдера).')
        self.mode = mode
        self._save()

    def decide(self, prompt):
        """('fast'|'strong'|None, level) for one turn of the main agent."""
        level = complexity(prompt)
        if self.mode == 'off' or not self.configured:
            return None, level
        if self.mode in ('fast', 'strong'):
            return self.mode, level
        return ('fast' if level == 'trivial' else 'strong'), level

    def begin(self, provider, prompt):
        """Before a turn: point the provider at the chosen model. Receipt dict for the journal, or None."""
        choice, level = self.decide(prompt)
        with self._lock:
            self.level, self.choice = level, choice
        if choice is None or type(getattr(provider, 'profile', None)) is not ModelProfile:
            return None
        if getattr(provider, 'office_generation', None) is not None:
            return None
        profile = self.fast if choice == 'fast' else self.strong
        provider.profile = profile
        self.shown_at = time.monotonic()
        return {'choice': choice, 'model': profile.model, 'level': level, 'mode': self.mode}

    def end(self, provider):
        """After a turn: the session's own profile again."""
        if type(getattr(provider, 'profile', None)) is ModelProfile and getattr(provider, 'profile') != self.base \
                and getattr(provider, 'profile') in (self.fast, self.strong):
            provider.profile = self.base

    def child_profile(self, role):
        """Office executors: fast, except implement lanes of a hard task (or a forced mode)."""
        if self.mode == 'off' or not self.configured:
            return None
        if self.mode in ('fast', 'strong'):
            return self.fast if self.mode == 'fast' else self.strong
        return self.strong if role == 'implement' and self.level == 'hard' else self.fast

    def badge(self, now=None):
        """Short label for the top bar right after a choice («⚡ быстрая» / «◆ сильная»), else ''."""
        now = time.monotonic() if now is None else now
        if self.choice not in LABELS or now - self.shown_at > BADGE_SECONDS:
            return ''
        return LABELS[self.choice]

    def status(self):
        lines = ['Маршрутизация моделей: ' + {'auto': 'авто', 'fast': 'всегда быстрая', 'strong': 'всегда сильная',
                                             'off': 'выключена'}[self.mode]]
        if self.configured:
            lines.append('⚡ быстрая: ' + self.fast.model + ' · ◆ сильная: ' + self.strong.model)
            lines.append('Авто: простые вопросы — быстрая; правки кода, многошаговые задачи и Workflow — сильная; '
                         'исполнители — быстрая, кроме реализации в сложной задаче.')
        else:
            lines.append('Не настроено: в profile.json добавьте "models": {"fast": "…", "strong": "…"} — модели '
                         'того же провайдера (тот же адрес и ключ).')
        lines.append('/route auto · /route fast · /route strong · /route off')
        return '\n'.join(lines)

    def command(self, arguments):
        word = arguments.strip()
        if word in ('', 'status'):
            return self.status()
        try:
            self.set_mode(word)
        except ValueError as exc:
            return str(exc)
        return {'auto': 'Маршрутизация: авто — со следующей задачи.', 'fast': 'Все задачи — быстрой модели (' +
                self.fast.model + ').' if self.fast else '', 'strong': 'Все задачи — сильной модели (' +
                (self.strong.model if self.strong else '') + ').', 'off': 'Маршрутизация выключена: модель сессии ' +
                self.base.model + '.'}[self.mode]


def route_badge(tui):
    """Top-bar fragments for the meter area: the chosen model for a few seconds after the turn starts."""
    router = getattr(getattr(tui, 'modes', None), 'model_router', None)
    if router is None:
        return []
    text = router.badge()
    if not text:
        return []
    shown = router.shown_at
    if router.__dict__.get('_redraw_for') != shown:
        # An idle screen is not redrawn by itself: one redraw when the badge's time is up takes it away.
        router._redraw_for = shown
        app = getattr(tui, 'app', None)
        if app is not None and callable(getattr(app, 'invalidate', None)):
            timer = threading.Timer(BADGE_SECONDS + 0.2, app.invalidate)
            timer.daemon = True
            timer.start()
    return [('class:meter.warm' if text.startswith('⚡') else 'class:meter.text', text), ('class:topbar', '  ')]
