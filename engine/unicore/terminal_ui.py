""
import os
import json
from pathlib import Path
import stat
import sqlite3
import tempfile
import re
import shutil
import sys
import functools
import unicodedata

ACCENT = "255;42;42"
BACKGROUND = "23;15;16"
TEXT = "232;220;213"
DIM = "122;107;104"
RESET = "\x1b[0m"


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text):
    text = str(text)
    if not _CONTROLS.search(text):          # the usual case, in every frame: nothing to remove
        return text
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")


def is_learning_command(command):
    """Keep local learning commands local for all Unicode whitespace separators."""
    return command.split(maxsplit=1)[:1] in (["/learn"], ["/preferences"])


def learning_reply(agent, command):
    """Local command only. Never route learning-management text to a model."""
    handler = getattr(agent, "learning_command", None) if agent is not None else None
    if agent is None:
        return "Обучение недоступно на экране приветствия. Сначала откройте рабочую сессию."
    if not callable(handler) or getattr(agent, "learning", None) is None:
        return "Локальное обучение не подключено к этой сессии. Запрос модели не отправлен."
    try:
        return clean(handler(command))
    except (ValueError, OSError, sqlite3.Error) as exc:
        return "Команда /learn не выполнена: " + clean(str(exc))


def colored(stream):
    """Plain (line) output in colour: a terminal, not «dumb», and no NO_COLOR."""
    return bool(screen(stream) and "NO_COLOR" not in os.environ)


def screen(stream):
    ""
    return bool(getattr(stream, "isatty", lambda: False)() and os.environ.get("TERM", "") != "dumb")


# What a colour means, the same on every screen (the accent stays the theme's own: the brand, your messages, the choice).
#   info   — where: files and folders, commands of the interface, keys, things to click
#   action — what the agent does: the verb of a step, the thoughts button, list marks
#   shell  — what runs in the terminal and code inside a sentence
#   ask    — what is searched or asked; warnings
# One-hue themes (Matrix, Grey) stay one-hue.
ROLE_COLORS = {'info': '#8fb8ff', 'action': '#b79cff', 'shell': '#7fd6d0', 'ask': '#f2c26b', 'ok': '#7ee0a4', 'bad': '#ff9a9a'}
MONO_THEMES = ('grey', 'matrix', 'amber')     # one hue: the roles use the theme's own text and dim
# Light pages (1.12): the pastel role colours are made for dark pages; on white they need their deep versions.
LIGHT_THEMES = ('redwhite', 'burgundy-cream', 'chrome')
LIGHT_ROLE_COLORS = {'info': '#1f5fbf', 'action': '#6a3fb5', 'shell': '#0f6e66', 'ask': '#8a5300', 'ok': '#1b7a3a',
                     'bad': '#b42318'}
METAL_THEMES = ('steel', 'gold', 'copper', 'chrome')     # brushed-metal edges with a passing glint (theme_fx)


# Muted, desaturated role colours for a strict theme: still told apart, nothing glows.
THEME_ROLES = {'onyx': {'info': '#7f9bb8', 'action': '#9890b4', 'shell': '#7aa39d', 'ask': '#bfa26c', 'ok': '#86a98d',
                        'bad': '#bf8080'}}


def role_colors(theme, text, dim):
    """role -> colour for a theme; `text` and `dim` are the theme's own (hex) for the one-hue themes."""
    if theme in THEME_ROLES:
        return dict(THEME_ROLES[theme])
    if theme in MONO_THEMES:
        return {'info': text, 'action': dim, 'shell': text, 'ask': text, 'ok': text, 'bad': dim}
    if theme in LIGHT_THEMES:
        return dict(LIGHT_ROLE_COLORS)
    return dict(ROLE_COLORS)


THEMES = {
    "host": {"name": "Красный", "accent": ACCENT, "background": BACKGROUND, "text": TEXT, "dim": DIM},
    "unicore": {"name": "[unicore] (рекомендуем)", "accent": "255;111;181", "background": "21;11;34", "text": "244;226;255", "dim": "143;120;171"},
    # Equal RGB channels, chosen on the xterm 256-color grayscale ramp.
    # Avoid blue-grey values that quantize to lavender on 256-color terminals.
    "grey": {"name": "Grey w/ White", "accent": "255;255;255", "background": "18;18;18", "text": "238;238;238", "dim": "158;158;158"},
    "matrix": {"name": "Matrix", "accent": "57;255;120", "background": "6;18;12", "text": "190;240;203", "dim": "103;166;121"},
    # 3.12 («строгую тёмно-серую, графитовую но чуть темнее, с чёрным фоном; разноцветное — тоже строго»)
    "onyx": {"name": "Оникс · строгий, чёрный", "accent": "132;140;150", "background": "0;0;0", "text": "214;217;221", "dim": "128;134;141"},
    "graphite": {"name": "Графит · строгий", "accent": "156;178;199", "background": "29;31;35", "text": "222;225;229", "dim": "128;134;142"},
    "cosmos": {"name": "Космос · мерцающие звёзды", "accent": "152;128;255", "background": "8;10;30", "text": "222;228;255", "dim": "112;120;168"},
    "vaporwave": {"name": "Vaporwave · закат", "accent": "255;113;206", "background": "28;16;52", "text": "255;233;250", "dim": "150;128;196"},
    "blocks": {"name": "Блоки · трава и земля", "accent": "106;190;48", "background": "30;25;20", "text": "232;224;204", "dim": "146;126;100"},
    "rainbow": {"name": "Радуга · анимация", "accent": "255;110;199", "background": "22;14;44", "text": "246;242;255", "dim": "150;140;190"},
    # R4.3.31: ten more. Every pair checked: text ≥ 10:1 on the page, quiet text ≥ 4.5:1 even on the top bar,
    # the accent ≥ 4.5:1 both ways (it is also a button with page-coloured letters).
    "nord": {"name": "Nord · северный", "accent": "136;192;208", "background": "46;52;64", "text": "229;233;240", "dim": "166;176;194"},
    "dracula": {"name": "Дракула · ночной", "accent": "189;147;249", "background": "40;42;54", "text": "248;248;242", "dim": "145;155;200"},
    "solarized": {"name": "Solarized · тёмный", "accent": "42;161;152", "background": "0;43;54", "text": "238;232;213", "dim": "147;164;166"},
    "gruvbox": {"name": "Gruvbox · тёплый", "accent": "250;189;47", "background": "40;40;40", "text": "235;219;178", "dim": "168;153;132"},
    "tokyo": {"name": "Токио · ночные огни", "accent": "122;162;247", "background": "26;27;38", "text": "192;202;245", "dim": "142;150;192"},
    "mocha": {"name": "Мокко · мягкий", "accent": "203;166;247", "background": "30;30;46", "text": "205;214;244", "dim": "147;153;178"},
    "ocean": {"name": "Океан · глубина", "accent": "64;196;255", "background": "10;24;38", "text": "214;234;248", "dim": "112;145;170"},
    "forest": {"name": "Лес · мох", "accent": "143;201;104", "background": "20;28;22", "text": "222;232;214", "dim": "132;152;124"},
    "amber": {"name": "Янтарь · ретро-монитор", "accent": "255;176;0", "background": "18;12;4", "text": "255;204;120", "dim": "180;132;60"},
    "monokai": {"name": "Monokai · классика", "accent": "166;226;46", "background": "39;40;34", "text": "248;248;242", "dim": "160;160;140"},
    # R4.3.57 (1.12: «красное с белым фоном, бургунди, металлические»). Light pages use deep role colours
    # (LIGHT_THEMES); the metal ones get brushed edges with a passing glint (theme_fx, METAL_THEMES).
    "redwhite": {"name": "Красный на белом · светлая", "accent": "196;18;48", "background": "255;255;255", "text": "24;18;20", "dim": "102;94;96"},
    "burgundy": {"name": "Бургунди · вино", "accent": "218;92;124", "background": "30;10;16", "text": "246;228;232", "dim": "168;126;136"},
    "burgundy-cream": {"name": "Бургунди на сливочном · светлая", "accent": "128;0;32", "background": "250;244;236", "text": "38;14;20", "dim": "110;86;92"},
    "steel": {"name": "Сталь · металл", "accent": "176;190;204", "background": "22;25;29", "text": "226;231;236", "dim": "134;143;153"},
    "gold": {"name": "Золото · металл", "accent": "214;175;55", "background": "20;16;8", "text": "242;234;212", "dim": "164;148;110"},
    "copper": {"name": "Медь · металл", "accent": "209;128;80", "background": "24;16;12", "text": "242;228;216", "dim": "166;136;116"},
    "chrome": {"name": "Хром · светлый металл", "accent": "60;74;90", "background": "232;235;239", "text": "18;20;24", "dim": "84;92;102"},
}


@functools.lru_cache(maxsize=16384)
def _char_cells(c):
    return 0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1


@functools.lru_cache(maxsize=8192)
def _cells_cached(text):
    return sum(map(_char_cells, text))


def cells(text):
    """Terminal columns of a text. 2.12 «быстрее, больше 30 кадров»: this ran for every character of every line in
    every frame (a third of a frame's time); ASCII is its length, the rest is cached by character and by line."""
    if text.isascii():
        return len(text)
    return _cells_cached(text) if len(text) <= 1024 else sum(map(_char_cells, text))


def fit(text, width):
    text = clean(text).replace("\n", " ").replace("\t", " ")
    size = cells(text)
    if size <= width:
        return text + " " * (width - size)
    room, used, end = max(0, width - 1), 0, 0
    for c in text:
        step = _char_cells(c)
        if used + step > room:
            break
        used += step
        end += 1
    return text[:end] + ("…" if width else "") + " " * max(0, width - used - 1)


VERIFICATION_LABELS = {
    "not_configured": "не задана", "not_run": "не выполнена",
    "passed": "пройдена для снимка", "failed": "не пройдена",
    "unknown": "исход неизвестен", "stale": "устарела",
}


def verification_status(payload):
    status = payload.get("status", "unknown")
    return status if isinstance(status, str) and status in VERIFICATION_LABELS else "unknown"


class TerminalUI:
    def __init__(self, state_dir=None):
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.theme = "unicore"
        self.context = None
        self._prompt_session = None
        self.mode = "single"
        self.execution_policy = None
        self.model_source_label = ""
        self.phase = "Готов"
        self.children = {}
        self.verifications = {}
        self.verification_calls = {}
        self.children_trimmed = False
        self.patch_progress = None
        self.multi_available = False
        self.theme_follows_host = False
        self.host_theme = os.environ.get("HOST_THEME", "")
        if self.host_theme in THEMES:
            self.theme = self.host_theme
            self.theme_follows_host = True
        if self.state_dir is not None:
            try:
                fd = os.open(self.state_dir / "terminal-theme.json", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "r", encoding="utf-8") as stream:
                    info = os.fstat(stream.fileno())
                    if stat.S_ISREG(info.st_mode) and info.st_size <= 1024:
                        value = json.loads(stream.read(1025))
                        if isinstance(value, dict) and isinstance(value.get("theme"), str):
                            name = value["theme"]
                            if name in THEMES:
                                self.theme = name
                                self.theme_follows_host = False
            except (OSError, ValueError, UnicodeError):
                pass

    @property
    def shown_theme(self):
        """The theme on screen: a live preview from the theme menu, otherwise the saved one."""
        preview = getattr(self, "theme_preview", None)
        return preview if preview in THEMES else self.theme

    @property
    def palette(self):
        from .accent import apply
        return apply(THEMES[self.shown_theme])

    def preview_theme(self, name):
        ""
        if name in ("auto", "host-auto", "follow"):
            name = self.host_theme if self.host_theme in THEMES else "host"
        self.theme_preview = name if name in THEMES else None

    def follow_host_theme(self):
        ""
        if self.state_dir is not None:
            try:
                os.unlink(self.state_dir / "terminal-theme.json")
            except FileNotFoundError:
                pass
        self.theme = self.host_theme if self.host_theme in THEMES else "unicore"
        self.theme_follows_host = self.host_theme in THEMES

    def set_theme(self, name):
        name = name.strip().lower()
        if name in ("auto", "host-auto", "follow"):
            self.follow_host_theme()
            return
        if name not in THEMES:
            raise ValueError("Нет такой темы. Есть: " + ", ".join(THEMES) + ".")
        if self.state_dir is not None:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".terminal-theme-", dir=self.state_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump({"version": 1, "theme": name}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, self.state_dir / "terminal-theme.json")
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        self.theme = name
        self.theme_follows_host = False

    def bind_office_progress(self, runtime, store, session_id, *, resumed):
        from .office_progress import OfficeProgress
        self.patch_progress = OfficeProgress(runtime)
        if resumed:
            try:
                rows, self.patch_progress.partial = store.recent_office_patch_events(session_id)
                for row in rows:
                    self.patch_progress.observe(row['kind'], row)
            except (OSError, ValueError, sqlite3.Error):
                self.patch_progress.partial = True

    def status_parts(self):
        """The status as ordered (kind, text) pieces; status_line() is exactly their ' · ' join."""
        children = list(self.children.values())
        completed = sum(status == "completed" for status in children)
        active = sum(status in ("created", "running") for status in children)
        failed = sum(status in ("failed", "cancelled", "limited", "interrupted") for status in children)
        scope = "последние" if self.children_trimmed else "наблюдено"
        parts = []
        if self.verifications:
            parts.append(("verification", self.verification_badge()))
        parts.append(("mode", str(self.mode)))
        if self.execution_policy is not None and self.execution_policy.selection == "auto":
            parts.append(("policy", "авто со следующей задачи"))
        autonomy = getattr(self, "autonomy_status", None)
        if callable(autonomy):
            parts.append(("autonomy", clean(autonomy())))
        if self.model_source_label:
            parts.append(("source", self.model_source_label))
        if getattr(self, "managed_copy", False):
            parts.append(("scope", "Рабочая копия, без autoapply в оригинал"))
        if getattr(self, "managed_office", False):
            parts.append(("scope", "Office: resume после проверок"))
        from .status_view import EFFORT
        parts.append(("effort", EFFORT))
        parts.append(("phase", str(self.phase)))
        if self.patch_progress is not None:
            label = self.patch_progress.label()
            if label:
                parts.append(("patches", label))
        if self.mode == "multi":
            parts.append(("swarm", f"Рой: {active} активны / {completed} завершены / {failed} остановлены / {len(children)} {scope}"))
        return parts

    def status_line(self):
        return clean(" · ".join(text for _, text in self.status_parts()))

    def verification_badge(self):
        for state in ('failed', 'unknown', 'stale', 'not_run', 'not_configured', 'passed'):
            count = sum(value == state for value in self.verifications.values())
            if count:
                return "Проверка снимка: " + VERIFICATION_LABELS[state] + f" ({count})"
        return ""

    def verification_summary(self):
        counts = {state: sum(value == state for value in self.verifications.values()) for state in VERIFICATION_LABELS}
        parts = [f"{VERIFICATION_LABELS[state]}: {count}" for state, count in counts.items() if count]
        return " · Заданная проверка снимка: " + "; ".join(parts) if parts else ""

    def _child_status(self, identifier, status):
        identifier = str(identifier)[:128]
        if identifier not in self.children and len(self.children) >= 256:
            expired = next(iter(self.children))
            del self.children[expired]
            self.verifications.pop(expired, None)
            self.children_trimmed = True
        self.children[identifier] = status

    def _verification_event(self, kind, payload):
        if kind == "tool_intent" and payload.get("name") == "verify_child":
            args = payload.get("arguments")
            call_id = payload.get("id")
            if (isinstance(call_id, str) and 0 < len(call_id) <= 128 and isinstance(args, dict)
                    and set(args) == {"session_id"} and isinstance(args["session_id"], str)
                    and (args["session_id"] in self.children or re.fullmatch(r"[0-9a-f]{32}", args["session_id"]))):
                if len(self.verification_calls) >= 256:
                    self.verification_calls.pop(next(iter(self.verification_calls)))
                self.verification_calls[call_id] = args["session_id"]
        elif kind == "tool_result" and payload.get("name") == "verify_child":
            call_id = payload.get("id")
            child = self.verification_calls.pop(call_id, None) if isinstance(call_id, str) else None
            if child is None:
                return
            known = child in self.children
            status = "unknown"
            verified_result = False
            raw = payload.get("result")
            try:
                value = json.loads(raw) if isinstance(raw, str) and len(raw) <= 16384 else None
                if (isinstance(value, dict) and value.get("ok") is True and value.get("session_id") == child
                        and value.get("scope") == "declared_check_on_child_snapshot"
                        and isinstance(value.get("status"), str)
                        and value["status"] in {"passed", "failed", "stale", "unknown", "timeout", "output_limit", "owned_group_not_quiescent"}):
                    status = verification_status(value)
                    verified_result = True
            except (ValueError, TypeError, RecursionError):
                pass
            if not known and verified_result:
                # A correlated backend result validates saved membership. This
                # is an observed completed child, not a restarted worker.
                self._child_status(child, "completed")
            if known or verified_result:
                self.verifications[child] = status
        elif kind in ("completed", "failed", "cancelled", "limited"):
            for child in self.verification_calls.values():
                if child in self.children:
                    self.verifications[child] = "unknown"
            self.verification_calls.clear()

    def observe(self, kind, payload):
        if self.patch_progress is not None and kind.startswith('ultra.'):
            self.patch_progress.observe(kind, payload)
        self._verification_event(kind, payload)
        phases = {"running": "Задача принята", "provider_start": "Модель работает",
                  "completed": "Завершено", "cancelled": "Остановлено",
                  "failed": "Ошибка", "limited": "Лимит ходов"}
        if kind in phases:
            self.phase = phases[kind]
        elif kind == "tool_intent":
            name = payload.get("name", "")
            special = {"delegate_tasks": "Распределение задач", "integrate_child": "Интеграция изменений",
                       "ask_expert": "Консультация эксперта", "ask_user": "Ждёт вашего ответа"}
            if name in special:
                self.phase = special[name]
            else:
                try:                     # the step's own words («Чтение», «Команда», «Поиск»), not «Инструмент: read_file»
                    from .tool_labels import _NAMES as _labels
                    self.phase = _labels.get(name) or "Инструмент: " + clean(name)
                except ImportError:
                    self.phase = "Инструмент: " + clean(name)
        elif kind == "ultra.child_created":
            self._child_status(payload.get("session_id", ""), "created")
            self.verifications[str(payload.get("session_id", ""))[:128]] = "not_run" if payload.get("verification_contract") else "not_configured"
        elif kind in ("ultra.verification_result", "ultra.verification_started", "ultra.child_inspected"):
            identifier = str(payload.get("session_id", ""))[:128]
            if identifier in self.children:
                if kind != "ultra.child_inspected" or isinstance(payload.get("declared_check"), dict):
                    status = verification_status(payload.get("declared_check", payload))
                    # A process receipt is provisional until the engine returns
                    # the backend's final snapshot-validity result for this call.
                    self.verifications[identifier] = "unknown" if kind == "ultra.verification_result" and status == "passed" else status
        elif kind == "ultra.child_result":
            self._child_status(payload.get("session_id", ""), str(payload.get("status", "unknown")))
        elif kind == "ultra.child_event":
            child_kind = payload.get("kind")
            if child_kind in ("running", "completed", "cancelled", "failed", "limited", "interrupted"):
                self._child_status(payload.get("session_id", ""), child_kind)
        elif kind == "ultra.integration_intent":
            self.phase = "Интеграция изменений"
        elif kind == "ultra.integration_complete":
            self.phase = "Изменения интегрированы"

    def footer(self):
        print("\n" + self.label(self.status_line(), stream=sys.stderr), file=sys.stderr)

    def command_context(self):
        from .commands import CommandContext
        callback = getattr(self, '_command_context', None)
        return callback() if callback else CommandContext(surface='plain', session=self.context is not None,
                                                           managed=getattr(self, 'managed_copy', False))

    def help(self):
        from .commands import command_help
        print(command_help(self.command_context()))

    def composer(self):
        if colored(sys.stdout):
            width = max(1, min(88, shutil.get_terminal_size((80, 24)).columns - 1))
            print(self.label("─" * width, stream=sys.stdout))
            print("  " + self.status_line())
            print("  /help · /theme · /mode · /status · /quit")
        return self.label("› ", stream=sys.stdout)

    def read_prompt(self):
        """Enhanced editing is optional; engine/approval input remain unchanged."""
        if colored(sys.stdout) and getattr(sys.stdin, "isatty", lambda: False)():
            try:
                from prompt_toolkit import PromptSession
                from .commands import command_completer
                from prompt_toolkit.filters import Condition
                from prompt_toolkit.history import InMemoryHistory
                from prompt_toolkit.key_binding import KeyBindings
                from prompt_toolkit.styles import Style
                from prompt_toolkit.output import ColorDepth
            except ImportError:
                pass
            else:
                if self._prompt_session is None:
                    bindings = KeyBindings()
                    @bindings.add("escape", "enter")
                    def newline(event):
                        event.current_buffer.insert_text("\n")
                    @bindings.add("enter")
                    def submit(event):
                        buffer = event.current_buffer
                        state = buffer.complete_state
                        if state is not None and state.current_completion is not None:
                            item = state.current_completion
                            buffer.apply_completion(item)
                            if not getattr(item, 'execute_on_enter', False):
                                return
                        buffer.validate_and_handle()
                    @bindings.add("tab")
                    def complete(event):
                        buffer = event.current_buffer
                        if buffer.complete_state is None:
                            buffer.start_completion(select_first=True)
                        elif buffer.complete_state.current_completion is not None:
                            buffer.apply_completion(buffer.complete_state.current_completion)
                        else:
                            buffer.complete_next()
                    @bindings.add("escape", filter=Condition(lambda: self._prompt_session is not None and self._prompt_session.default_buffer.complete_state is not None))
                    def dismiss_completion(event):
                        event.current_buffer.cancel_completion()
                    self._prompt_session = PromptSession(
                        history=InMemoryHistory(), key_bindings=bindings,
                        completer=command_completer(self.command_context),
                        complete_while_typing=Condition(lambda: self._prompt_session is not None and self._prompt_session.default_buffer.text.lstrip().startswith('/')),
                    )
                p = self.palette
                color = "#" + "".join(f"{int(v):02x}" for v in p["accent"].split(";"))
                background = "#" + "".join(f"{int(v):02x}" for v in p["background"].split(";"))
                dim = "#" + "".join(f"{int(v):02x}" for v in p["dim"].split(";"))
                return self._prompt_session.prompt(
                    [("class:prompt", "› ")],
                    color_depth=(ColorDepth.DEPTH_24_BIT if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") else None),
                    bottom_toolbar=lambda: [("class:bottom-toolbar", " " + self.status_line() + "\n Enter отправить · Alt+Enter новая строка · Tab команды · ↑ история ")],
                    style=Style.from_dict({"prompt": color + " bold", "bottom-toolbar": "noreverse bg:" + background + " " + dim}),
                )
        return input(self.composer())

    def theme_menu(self):
        print("\n" + self.label("Темы", stream=sys.stdout))
        for index, (name, value) in enumerate(THEMES.items(), 1):
            marker = "●" if name == self.theme else " "
            print(f"  {index} {marker} {value['name']}  [{name}]")
        print("  Enter — оставить текущую тему")

    def redraw(self):
        if self.context:
            args, kwargs = self.context
            self.header(*args, **kwargs)

    def label(self, text, stream=None):
        stream = stream if stream is not None else sys.stderr
        text = clean(text)
        return "\x1b[1;38;2;" + self.palette["accent"] + "m" + text + RESET if colored(stream) else text

    def header(self, profile, project, session_id, *, resumed=False, allow_write=False, allow_command=False):
        self.context = ((profile, project, session_id), dict(resumed=resumed, allow_write=allow_write, allow_command=allow_command))
        out = sys.stderr
        if not colored(out):
            print("[unicore] · " + clean(profile.model), file=out)
            print("Session: " + clean(session_id), file=out)
            return
        width = max(8, min(88, shutil.get_terminal_size((80, 24)).columns - 1))
        inner = width - 4

        def line(text, color=None, bold=False, rainbow=False):
            color = color or self.palette["text"]
            text = fit(text, inner)
            style = "\x1b[48;2;" + self.palette["background"] + ";38;2;" + color + (";1m" if bold else "m")
            if rainbow:
                spectrum = ("255;111;181", "255;166;104", "244;220;112", "126;224;164", "118;194;255", "192;150;255")
                painted = "".join("\x1b[38;2;" + spectrum[index % len(spectrum)] + "m" + char for index, char in enumerate(text.rstrip()))
                text = painted + " " * (inner - cells(text.rstrip()))
            print(style + "│ " + text + " │" + RESET, file=out)

        edge = "\x1b[38;2;" + self.palette["accent"] + "m"
        print(edge + "╭" + "─" * (width - 2) + "╮" + RESET, file=out)
        line("[unicore]", self.palette["accent"], True, rainbow=self.theme == "unicore")
        if self.theme == "unicore":
            line("Агентная среда разработки", self.palette["accent"])
        line(self.palette["name"], self.palette["dim"])
        line("HOST · " + ("SESSION RESUMED" if resumed else "NEW SESSION"), self.palette["dim"])
        from .status_view import EFFORT, mode_word
        line("Режим    " + mode_word(self.mode) + " · " + EFFORT, self.palette["dim"])
        line("Model    " + profile.model)
        line("Project  " + str(project))
        line("Session  " + session_id, self.palette["dim"])
        line("Context  " + str(profile.context_window) + "   Slots  " + str(profile.slots), self.palette["dim"])
        line("Write " + ("enabled" if allow_write else "ask")
             + "   Commands " + ("enabled" if allow_command else "ask"), self.palette["dim"])
        print(edge + "╰" + "─" * (width - 2) + "╯" + RESET, file=out)
