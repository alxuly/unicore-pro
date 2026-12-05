""
import importlib.util
import json
import os
from pathlib import Path

PLUGINS_DIRNAME = 'plugins'

_state_dir = None
_errors = []                     # [(plugin name, short reason)] — import failures, shown in words
_loaded = []                     # names imported without error
_activated = False
_local_commands = {}             # '/name' -> handler(tui, arguments) -> bool
_turn_hooks = []                 # fn(answer_text, actions) — actions: tool names run this turn
_statistic_hooks = []            # fn(rows, session_id, conf) -> str | None


# --------------------------------------------------------------------------- discovery (no import needed)
def _root(state_dir):
    return Path(state_dir) / PLUGINS_DIRNAME


def plugin_dirs(state_dir):
    """Each real sub-directory of <state>/plugins/, by name; symlinks and dotfolders ignored."""
    try:
        root = _root(state_dir)
        if not root.is_dir():
            return []
        out = []
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.is_dir() and not entry.name.startswith('.') and not entry.is_symlink():
                out.append(entry)
        return out
    except OSError:
        return []


def command_roots(state_dir, kind):
    """(scope, path) for every plugin's commands/ or agents/ — custom_commands puts these FIRST."""
    sub = 'commands' if kind == 'commands' else 'agents'
    return [('плагин', directory / sub) for directory in plugin_dirs(state_dir)]


# --------------------------------------------------------------------------- registration API (for plugins)
def register_command(name, handler):
    """A local command printed by the plugin itself (not sent to the model). name like '/proof'."""
    if isinstance(name, str) and name.startswith('/') and callable(handler):
        _local_commands[name] = handler


def on_turn_end(fn):
    """fn(answer_text, actions): called after each completed turn. actions — tool names run this turn."""
    if callable(fn):
        _turn_hooks.append(fn)


def on_statistic(fn):
    """fn(rows, session_id, conf) -> str: an extra section appended to /statistic."""
    if callable(fn):
        _statistic_hooks.append(fn)


def state_dir():
    """The <state> folder, so a plugin can keep its own <state>/<name>.json next to update.json."""
    return _state_dir


# --------------------------------------------------------------------------- loading the Python entry
def _manifest(directory):
    path = directory / 'plugin.json'
    if path.is_file() and not path.is_symlink():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
    return {}


def _entry_module(directory):
    """The plugin's Python file: manifest "python", else <name>.py, else plugin.py. None when there is none."""
    named = _manifest(directory).get('python')
    candidates = ([named] if isinstance(named, str) and named else []) + [directory.name + '.py', 'plugin.py']
    for candidate in candidates:
        if not isinstance(candidate, str) or '/' in candidate or '\\' in candidate or candidate.startswith('.'):
            continue
        path = directory / candidate
        if path.is_file() and not path.is_symlink():
            return path
    return None


def load(state_dir_value):
    """Import each plugin's Python entry once. An import error is recorded, never raised."""
    for directory in plugin_dirs(state_dir_value):
        if directory.name in _loaded:
            continue
        entry = _entry_module(directory)
        if entry is None:
            continue
        module_name = 'unicore_plugin_' + directory.name
        try:
            spec = importlib.util.spec_from_file_location(module_name, str(entry))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _loaded.append(directory.name)
        except BaseException as exc:            # noqa: BLE001 - a plugin never takes the agent down with it
            _errors.append((directory.name, type(exc).__name__ + ': ' + ' '.join(str(exc).split())[:160]))


def _add_bin_to_path(state_dir_value):
    """Prepend each plugin's bin/ to PATH, as the Claude Code convention expects."""
    extra = []
    for directory in plugin_dirs(state_dir_value):
        binary = directory / 'bin'
        if binary.is_dir() and not binary.is_symlink():
            extra.append(str(binary))
    if extra:
        os.environ['PATH'] = os.pathsep.join(extra + [os.environ.get('PATH', '')])


def activate(state_dir_value, *, managed=False):
    """The one entry point the loader calls. Never raises. Managed/office sessions run without plugins."""
    global _state_dir, _activated
    _state_dir = str(Path(state_dir_value))
    if managed or _activated:
        return
    _activated = True
    try:
        ensure_seeded(state_dir_value)
    except Exception:                           # noqa: BLE001 - seeding is a convenience, not a requirement
        pass
    try:
        _add_bin_to_path(state_dir_value)
    except Exception:                           # noqa: BLE001
        pass
    load(state_dir_value)


# --------------------------------------------------------------------------- seeding the built-in plugins
def _builtin_root():
    return Path(__file__).resolve().parent / 'plugins_builtin'


def ensure_seeded(state_dir_value):
    """Copy any built-in plugin template into <state>/plugins/<name>/ when it is not already there. The copy in
    state is what runs and what survives updates; the template in _bundled travels with the product."""
    import shutil
    source_root = _builtin_root()
    if not source_root.is_dir():
        return
    target_root = _root(state_dir_value)
    for source in sorted(source_root.iterdir()):
        if not source.is_dir() or source.name.startswith('.'):
            continue
        target = target_root / source.name
        if target.exists():
            continue
        target_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copytree(str(source), str(target))


# --------------------------------------------------------------------------- hook points (called by the core)
def errors_text():
    """One line about plugins that failed to import, or '' when all is well."""
    if not _errors:
        return ''
    return 'Плагины с ошибкой импорта (пропущены, агент работает нормально): ' + \
           '; '.join('%s — %s' % (name, reason) for name, reason in _errors)


def run_local_command(tui, command):
    """A plugin's own /command. Returns True/False when a plugin handled it, None when no plugin owns the name."""
    parts = command.split()
    name = parts[0] if parts else command
    handler = _local_commands.get(name)
    if handler is None:
        return None
    arguments = command[len(name):].strip()
    try:
        return bool(handler(tui, arguments))
    except Exception as exc:                     # noqa: BLE001 - a plugin bug is not a crash
        try:
            tui.notice('Плагин не смог выполнить ' + name + ': ' + type(exc).__name__)
        except Exception:                        # noqa: BLE001
            pass
        return True


def turn_completed(agent, answer):
    """After a finished turn: hand each turn hook the answer text and the tool names run this turn."""
    if not _turn_hooks:
        return
    actions = _turn_actions(agent)
    for fn in list(_turn_hooks):
        try:
            fn(answer if isinstance(answer, str) else '', actions)
        except Exception:                        # noqa: BLE001
            pass


def statistic_extra(rows, session_id, conf):
    """Extra /statistic sections contributed by plugins; [] when none."""
    out = []
    for fn in list(_statistic_hooks):
        try:
            line = fn(rows, session_id, conf)
            if line:
                out.append(str(line))
        except Exception:                        # noqa: BLE001
            pass
    return out


def _turn_actions(agent):
    """Tool names actually run in the latest generation of the agent's session; [] on any trouble.

    Read-only and lock-free: it opens its OWN read-only connection to sessions.sqlite3 rather than touching the
    live store's connection or lock. The truth-meter is advisory and must never delay a turn or disturb the
    authoritative journal (acquiring the store lock here could stall every turn)."""
    try:
        import sqlite3
        store = getattr(agent, 'store', None)
        session_id = getattr(agent, 'session_id', None)
        path = getattr(store, 'path', None)
        if not path or not session_id:
            return []
        # as_uri(): «file:///C:/Users/x/blackout%20project/…» — a plain 'file:' + str(path) breaks on Windows
        # backslashes and on spaces, and the read would fail silently (every claim then looked unsupported).
        connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
        try:
            connection.row_factory = sqlite3.Row
            generation = connection.execute(
                'SELECT max(generation) FROM v2_attempts WHERE session_id=?', (session_id,)).fetchone()[0]
            if generation is None:
                return []
            rows = connection.execute(
                "SELECT tool_name, kind, state FROM v2_actions WHERE session_id=? AND generation=?",
                (session_id, generation)).fetchall()
        finally:
            connection.close()
        return [(row['tool_name'] or row['kind']) for row in rows
                if row['state'] in ('completed', 'executed', 'started')]
    except Exception:                            # noqa: BLE001
        return []


# A plugin's Python entry is imported as a stand-alone module (no package), so it cannot do `from . import
# plugins`. Expose this host module under a stable import name instead: a plugin does `import unicore_plugins`.
import sys as _sys
_sys.modules.setdefault('unicore_plugins', _sys.modules[__name__])
