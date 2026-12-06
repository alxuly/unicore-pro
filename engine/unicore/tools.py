"""Explicitly authorized local tools. Permissions are not an OS sandbox."""
from . import platform_compat
import copy
import codecs
import hashlib
from contextlib import contextmanager
import json
import math
import fnmatch
import difflib
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid

MAX_FILE_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 65536
MAX_CONTENT_FINGERPRINT_BYTES = 65536
MAX_TAIL_BYTES = 16384
MAX_CAPTURE_BYTES = 8 * 1024 * 1024
MAX_SCAN_FILES = 10000
MAX_SEARCH_WALK = 400000      # search without ripgrep or git: the walk itself is bounded by time and bytes
MAX_SCAN_BYTES = 8 * 1024 * 1024
EXCLUDED = {'.git', '.venv', 'venv', 'node_modules', '.unicore', '.omx',
            '.superpowers', '.state', '__pycache__'}


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ToolOutcomeUncertain(RuntimeError):
    pass


def _schema(name, description, properties, required=()):
    return {'type': 'function', 'function': {'name': name, 'description': description,
            'parameters': {'type': 'object', 'properties': properties,
                           'required': list(required), 'additionalProperties': False}}}


_NON_ASCII = re.compile(r'[^\x20-\x7e]')


def _escape_unprintable(match):
    char = match.group()
    if char.isprintable():
        return char  # letters of any script stay readable: 2-3 bytes instead of a 6-byte escape
    code = ord(char)
    if code > 0xffff:
        code -= 0x10000
        return '\\u%04x\\u%04x' % (0xd800 + (code >> 10), 0xdc00 + (code & 0x3ff))
    return '\\u%04x' % code


def _dumps(value):
    """JSON for the model: printable text of any script is kept as is; control, format, bidi and other
    non-printable characters are escaped, so a result can never carry terminal controls."""
    return _NON_ASCII.sub(_escape_unprintable, json.dumps(value, ensure_ascii=False))


def _under(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


_TYPE_NAMES = {dict: 'object', list: 'array', str: 'string', bool: 'boolean', int: 'integer', float: 'number',
               type(None): 'null'}


def _kind_of(value):
    return _TYPE_NAMES.get(type(value), type(value).__name__)


def repair_arguments(value, schema):
    """What a small model gets wrong in a call, put right before the check — only where the schema leaves one
    reading (6.12, from OpenCode's tool-input-repair): "20" for an integer, "false" for a boolean, an object or array
    sent as a JSON string, null or {} on an optional field, an unknown key of a closed object. Returns the value."""
    kind = schema.get('type') if isinstance(schema, dict) else None
    if kind in ('object', 'array') and isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if (kind == 'object' and isinstance(parsed, dict)) or (kind == 'array' and isinstance(parsed, list)):
            value = parsed
    if kind == 'integer' and isinstance(value, str) and re.fullmatch(r'\s*-?\d{1,15}\s*', value):
        return int(value)
    if kind == 'integer' and isinstance(value, float) and value.is_integer():
        return int(value)
    if kind == 'number' and isinstance(value, str) and re.fullmatch(r'\s*-?\d{1,15}(\.\d{1,15})?\s*', value):
        return float(value) if '.' in value else int(value)
    if kind == 'boolean' and isinstance(value, str) and value.strip().lower() in ('true', 'false'):
        return value.strip().lower() == 'true'
    if kind == 'array' and isinstance(value, list):
        return [repair_arguments(item, schema.get('items', {})) for item in value]
    if kind == 'object' and isinstance(value, dict):
        props = schema.get('properties', {})
        required = set(schema.get('required', ()))
        fixed = {}
        for key, item in value.items():
            if key not in props:
                if schema.get('additionalProperties') is False:
                    continue                                   # a key the tool does not have: dropped
                fixed[key] = item
                continue
            if key not in required and (item is None or item == {}) and props[key].get('type') != 'object':
                continue                                       # «nothing» on an optional field: as if absent
            fixed[key] = repair_arguments(item, props[key])
        return fixed
    return value


def _validate(value, schema, path=''):
    """The check of a call's arguments; the error names the field, what it expected and what came (6.12: a small
    model that sent "timeout": "60" learns which field to fix)."""
    where = path or 'arguments'
    kind = schema.get('type')
    valid = {'object': lambda: isinstance(value, dict),
             'array': lambda: isinstance(value, list),
             'string': lambda: isinstance(value, str),
             'boolean': lambda: isinstance(value, bool),
             'integer': lambda: isinstance(value, int) and not isinstance(value, bool),
             'number': lambda: isinstance(value, (int, float)) and not isinstance(value, bool)
                       and math.isfinite(value)}
    if kind not in valid or not valid[kind]():
        raise ToolError('invalid_arguments', '%s: expected %s, got %s' % (where, kind, _kind_of(value)))
    if kind == 'object':
        missing = [key for key in schema.get('required', ()) if key not in value]
        if missing:
            raise ToolError('invalid_arguments', 'missing required argument%s: %s' % (
                's' if len(missing) > 1 else '', ', '.join((path + '.' if path else '') + key for key in missing)))
        props = schema.get('properties', {})
        if schema.get('additionalProperties') is False:
            unknown = [key for key in value if key not in props]
            if unknown:
                raise ToolError('invalid_arguments', 'unknown argument %s (this tool takes: %s)' % (
                    ', '.join(repr(key) for key in unknown[:5]), ', '.join(props) or 'nothing'))
        for key, item in value.items():
            if key in props:
                _validate(item, props[key], (path + '.' if path else '') + key)
    elif kind == 'array':
        if len(value) < schema.get('minItems', 0) or len(value) > schema.get('maxItems', 10000):
            raise ToolError('invalid_arguments', '%s: %d items, allowed %d–%d' % (
                where, len(value), schema.get('minItems', 0), schema.get('maxItems', 10000)))
        for number, item in enumerate(value):
            _validate(item, schema.get('items', {}), '%s[%d]' % (where, number))
    elif kind == 'string':
        if len(value) < schema.get('minLength', 0) or len(value) > schema.get('maxLength', MAX_FILE_BYTES):
            raise ToolError('invalid_arguments', '%s: %d characters, allowed %d–%d' % (
                where, len(value), schema.get('minLength', 0), schema.get('maxLength', MAX_FILE_BYTES)))
        if '\x00' in value:
            raise ToolError('invalid_arguments', '%s: NUL is not allowed' % where)
    elif kind in ('number', 'integer'):
        if value < schema.get('minimum', -math.inf) or value > schema.get('maximum', math.inf):
            raise ToolError('invalid_arguments', '%s: %s is outside %s–%s' % (
                where, value, schema.get('minimum', '-inf'), schema.get('maximum', 'inf')))
    if 'enum' in schema and value not in schema['enum']:
        raise ToolError('invalid_arguments', '%s: %r is not one of %s' % (
            where, value, ', '.join(repr(item) for item in schema['enum'][:12])))


ALIASES = {
    'bash': 'run_command', 'shell': 'run_command', 'sh': 'run_command', 'terminal': 'run_command', 'exec': 'run_command',
    'execute': 'run_command', 'execute_command': 'run_command', 'run': 'run_command', 'run_shell': 'run_command',
    'run_bash': 'run_command', 'cmd': 'run_command', 'command': 'run_command',
    'cat': 'read_file', 'read': 'read_file', 'open_file': 'read_file', 'view': 'read_file', 'view_file': 'read_file',
    'str_replace': 'edit_file', 'str_replace_editor': 'edit_file', 'apply_edit': 'edit_file', 'edit': 'edit_file',
    'replace': 'edit_file', 'patch': 'edit_file', 'apply_patch': 'edit_file',
    'write': 'write_file', 'create_file': 'write_file', 'save_file': 'write_file',
    'grep': 'search_files', 'rg': 'search_files', 'search': 'search_files', 'find': 'search_files',
    'ls': 'list_files', 'list_dir': 'list_files', 'list_directory': 'list_files', 'glob': 'list_files',
}


_MARKUP = re.compile(r'</parameter>\s*<parameter=|</parameter>\s*</function>')   # the seam of a swallowed argument


def _tool_markup_check(arguments, path=''):
    """llama.cpp #33752 (6.12, review): an empty parameter of a Qwen call can swallow the next one, and the call's own
    markup (<parameter=…>, </parameter>) then lands in the text written to the file. Refused before anything is
    written, with what to do instead."""
    if isinstance(arguments, dict):
        for key, value in arguments.items():
            _tool_markup_check(value, (path + '.' if path else '') + key)
    elif isinstance(arguments, list):
        for number, value in enumerate(arguments):
            _tool_markup_check(value, '%s[%d]' % (path, number))
    elif isinstance(arguments, str) and _MARKUP.search(arguments):
        raise ToolError('invalid_arguments', '%s contains tool-call markup (<parameter=…>, </parameter>): an empty '
                        'argument swallowed the next one. Nothing was written. Call again; to delete text send '
                        'new_text as an empty string in its own field, and put boolean fields first' % (path or 'arguments'))


def command_line(arguments):
    """A command given as one line (6.12, OpenCode/Claude Code: small models are used to a string, not an argv list)
    becomes argv for the shell — the same permissions, rules and hooks then see the same argv as before."""
    line = arguments.get('command')
    if 'argv' not in arguments and isinstance(line, str) and line.strip():
        arguments['argv'] = ['cmd', '/c', line] if platform_compat.IS_WINDOWS else ['sh', '-c', line]
        del arguments['command']
    elif 'argv' in arguments and 'command' in arguments:
        del arguments['command']                       # both: argv decides
    if not isinstance(arguments.get('argv'), list):
        raise ToolError('invalid_arguments', 'give command (one command line) or argv (a list)')


def unknown_tool_hint(name, available):
    """What to call instead of a tool the model made up (6.12: `bash`, `str_replace`, `cat` from other agents)."""
    names = [item for item in available if isinstance(item, str)]
    want = ALIASES.get(str(name).strip().lower().replace('-', '_'))
    if want in names:
        return 'Use "%s" instead (call it with its own arguments).' % want
    import difflib
    close = difflib.get_close_matches(str(name), names, n=3, cutoff=0.6)
    if close:
        return 'Did you mean: %s? Use a tool from the available tool list.' % ', '.join(close)
    return 'Please use a tool from the available tool list.'


def apply_edits(text, edits):
    """(new text, replacement count, [how each edit matched]) for multi_edit items applied in order; ToolError names
    the failing item. A single edit may match tolerantly (edit_match.py): line ends or indentation, when unique."""
    from . import edit_match
    total, matched = 0, []
    for number, item in enumerate(edits, 1):
        old, new = item['old_text'], item['new_text']
        prefix = 'edits[%d]: (after earlier edits) ' % number
        count = text.count(old)
        if item.get('replace_all') is True:
            if count < 1:
                raise ToolError('no_match', edit_match.no_match_message(text, old, prefix))
            text = text.replace(old, new)
            total += count
            matched.append('exact')
            continue
        if count > 1:
            raise ToolError('non_unique_match', edit_match.non_unique_message(text, old, count, prefix))
        changed, how = edit_match.replace(text, old, new)
        if changed is None:
            raise ToolError('no_match', edit_match.no_match_message(text, old, prefix))
        text = changed
        total += 1
        matched.append(how)
    return text, total, matched


class ToolExecutor:
    def __init__(self, root, *, allow_write=False, allow_command=False, approve=None,
                 artifacts=None, cancel_event=None, allow_web=False):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError('Project root must be a directory')
        self.allow_write = allow_write
        self.allow_command = allow_command
        self.allow_web = allow_web
        # permission_modes.PermissionLadder in the full-screen interface: decides writes/commands before the flags.
        self.permission_gate = None
        self.live_output = None       # live_steps.LiveTail: the running command's last output lines for the interface
        # 2.12 «клацнуть — и команда уходит в фон»: the interface sets it; the running command is handed to the
        # background jobs (jobs.JobManager.adopt) and the model gets its job id instead of waiting for the end.
        self.detach_event = threading.Event()
        self.background = None        # jobs.JobManager, set by jobs.register
        # Which allow flag (or approval) a tool needs; extensions declare theirs in add_tool.
        self._permissions = {'edit_file': 'write', 'write_file': 'write', 'multi_edit': 'write', 'run_command': 'command'}
        self.approve = approve
        # questions.ask_user: the interface's way to ask the person (TUI.ask_questions); None — nobody to ask
        # (headless, scheduled, bench), and the model is told to decide itself.
        self.ask_person = None
        # diagnostics.Diagnostics: write/edit results then carry a `diagnostics` block (opt-in, set by cli.py).
        self.diagnostics = None
        self.snapshots = None        # snapshots.ProjectSnapshots, set by cli.py
        self.artifacts = Path(artifacts).resolve() if artifacts is not None else None
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        from .managed_workspace import scope_for,ManagedWorkspaceError
        self._managed_layout=scope_for(self.root)
        if self._managed_layout is not None:
            if self.artifacts is None:raise ManagedWorkspaceError('Managed tools require contained artifacts')
            self._managed_layout.contains(self.artifacts)
        self._approval_lock = threading.Lock()
        self._artifact_lock = threading.Lock()
        self._artifact_dir = None
        string = {'type': 'string'}
        path = {'type': 'string', 'minLength': 1, 'maxLength': 4096}
        self._tools = {}
        core = [
            (_schema('read_file', 'Read a UTF-8 project file (up to 64 KiB per call). For a large file pass start_line '
                     '(1-based) and max_lines to read a part; the result reports start_line, end_line and total_lines.',
                     {'path': path, 'start_line': {'type': 'integer', 'minimum': 1, 'maximum': 10**9},
                      'max_lines': {'type': 'integer', 'minimum': 1, 'maximum': 100000}}, ['path']), self._read_file),
            (_schema('read_file_chunk',
                     'Read a bounded chunk of a large UTF-8 project file. Byte offsets must be character boundaries. '
                     'Continue with next_offset and expected_fingerprint. Files up to 65536 bytes use content+metadata '
                     'fingerprints; larger files use metadata only and may miss same-size rewrites. '
                     'Set require_content_fingerprint=true to reject that weaker mode. Not an atomic snapshot; '
                     'only the returned chunk is UTF-8 validated. Default limit 4096 bytes.',
                     {'path': path,
                      'offset_bytes': {'type': 'integer', 'minimum': 0, 'maximum': 2**63 - 1},
                      'limit_bytes': {'type': 'integer', 'minimum': 1, 'maximum': MAX_TEXT_BYTES},
                      'expected_fingerprint': {'type': 'string', 'minLength': 64, 'maxLength': 64},
                      'require_content_fingerprint': {'type': 'boolean'}}, ['path']),
             self._read_file_chunk),
            (_schema('list_files', 'List project files recursively, excluding private/runtime directories. '
                     'glob filters by file name or relative path, e.g. "*.py" or "src/**/test_*.py".',
                     {'path': path, 'glob': {'type': 'string', 'minLength': 1, 'maxLength': 256}}), self._list_files),
            (_schema('search_files', 'Find text in project files and return path, line number and line. Literal by default; '
                     'regex=true treats query as a regular expression (Python syntax). glob limits the files, e.g. "*.py".',
                     {'query': {'type': 'string', 'minLength': 1, 'maxLength': 1024}, 'path': path,
                      'regex': {'type': 'boolean'}, 'ignore_case': {'type': 'boolean'},
                      'glob': {'type': 'string', 'minLength': 1, 'maxLength': 256}}, ['query']), self._search_files),
            (_schema('edit_file', 'Replace exactly one old_text occurrence in an existing file; requires write permission. '
                     'old_text must match the file verbatim and be unique: include surrounding lines. '
                     'replace_all=true replaces every occurrence instead (rename a symbol).',
                     {'path': path, 'old_text': dict(string, minLength=1), 'new_text': string,
                      'replace_all': {'type': 'boolean'}},
                     ['path', 'old_text', 'new_text']), self._edit_file),
            (_schema('multi_edit', 'Apply several old_text -> new_text replacements to one file at once, in order, '
                     'each on the result of the previous one; all or nothing. Same rules per item as edit_file '
                     '(verbatim, unique unless replace_all). Requires write permission.',
                     {'path': path, 'edits': {'type': 'array', 'minItems': 1, 'maxItems': 50, 'items': {
                         'type': 'object', 'additionalProperties': False, 'required': ['old_text', 'new_text'],
                         'properties': {'old_text': dict(string, minLength=1), 'new_text': string,
                                        'replace_all': {'type': 'boolean'}}}}},
                     ['path', 'edits']), self._multi_edit),
            (_schema('write_file', 'Create a new UTF-8 file (missing parent directories are created); refuses an existing path '
                     'unless overwrite=true, which replaces the whole file (prefer edit_file for small changes). '
                     'Requires write permission.',
                     {'path': path, 'content': string, 'overwrite': {'type': 'boolean'}}, ['path', 'content']), self._write_file),
            (_schema('run_command', 'Run a command locally. Either command: one shell command line as you would type it '
                     '(run with sh -c; pipes and && work), or argv: the program and its arguments, e.g. ["git", "status"]. '
                     'No state is kept between calls: pass cwd. A command still running at its timeout (default 60 s) goes '
                     'on in the background. Command permission grants host process authority, not isolation.',
                     {'command': {'type': 'string', 'minLength': 1, 'maxLength': 32768},
                      'argv': {'type': 'array', 'items': {'type': 'string', 'maxLength': 32768}, 'minItems': 1, 'maxItems': 256},
                      'cwd': path, 'timeout': {'type': 'number', 'minimum': 0.05, 'maximum': 300}}, []), self._run_command),
            (_schema('update_plan', 'Show the user your plan for a multi-step task and keep it current. Send the whole list '
                     'every time; exactly one step should be in_progress while you work. Changes nothing on disk.',
                     {'steps': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': {
                         'type': 'object', 'additionalProperties': False, 'required': ['text', 'status'],
                         'properties': {'text': {'type': 'string', 'minLength': 1, 'maxLength': 200},
                                        'status': {'type': 'string', 'enum': ['pending', 'in_progress', 'done']}}}}},
                     ['steps']), self._update_plan),
        ]
        from .questions import SCHEMA as _ask_schema
        core.append((_ask_schema, self._ask_user))
        for schema, handler in core:
            self.add_tool(schema, handler)
        self.add_tool(self._load_tools_schema(sorted(self.DEFERRED), registered=True), self._load_tools)

    # Rarely needed tools: their full descriptions are not sent with every request (about 6 KB). The model sees
    # their names and purposes in load_tools and gets the full description on demand; a direct call by name is
    # accepted too (engine.py). Saves the bytes the model reads on every step.
    DEFERRED = frozenset(('read_file_chunk', 'skill_manage', 'self_rules', 'ask_user_model', 'session_search',
                          'unicore_help', 'web_fetch', 'web_search', 'start_command', 'command_output', 'stop_command'))

    def schemas(self):
        """The tools sent with the next request: everything visible, minus deferred tools not loaded yet."""
        hidden = getattr(self, 'hidden_tools', ())
        loaded = self.__dict__.setdefault('loaded_tools', set())
        waiting = [name for name in self._tools if name in self.DEFERRED and name not in loaded and name not in hidden]
        result = [copy.deepcopy(item[0]) for name, item in self._tools.items()
                  if name not in hidden and name not in waiting and name != 'load_tools']
        if waiting:
            result.append(self._load_tools_schema(waiting))
        return result

    def deferred_schemas(self):
        """Full schemas of the deferred tools not sent with the next request (callable by name all the same)."""
        hidden = getattr(self, 'hidden_tools', ())
        loaded = self.__dict__.setdefault('loaded_tools', set())
        return [copy.deepcopy(item[0]) for name, item in self._tools.items()
                if name in self.DEFERRED and name not in loaded and name not in hidden]

    def all_schemas(self):
        hidden = getattr(self, 'hidden_tools', ())
        return [copy.deepcopy(item[0]) for name, item in self._tools.items() if name not in hidden and name != 'load_tools']

    def mark_loaded(self, names):
        self.__dict__.setdefault('loaded_tools', set()).update(name for name in names if name in self._tools)

    def _load_tools_schema(self, waiting, registered=False):
        if registered:                 # the registered copy only validates arguments; schemas() sends a fresh one
            return _schema('load_tools', 'Load full descriptions of more tools.',
                           {'names': {'type': 'array', 'minItems': 1, 'maxItems': 16,
                                      'items': {'type': 'string', 'enum': list(waiting)}}}, ['names'])
        lines = []
        for name in waiting:
            text = self._tools[name][0]['function'].get('description', '')
            first = re.split(r'(?<=[.;])\s', text, maxsplit=1)[0]
            lines.append(name + ': ' + (first if len(first) <= 110 else first[:107] + '...'))
        return _schema('load_tools', 'More tools exist than are described here. Call load_tools with the names you need '
                       'and their full descriptions arrive with your next step (or call one directly by name). '
                       'Available: ' + ' | '.join(lines),
                       {'names': {'type': 'array', 'minItems': 1, 'maxItems': 16,
                                  'items': {'type': 'string', 'enum': list(waiting)}}}, ['names'])

    def _ask_user(self, args):
        from .questions import ask
        return ask(self, args)

    def _load_tools(self, args):
        names = [name for name in args.get('names', []) if name in self.DEFERRED and name in self._tools]
        self.mark_loaded(names)
        return {'loaded': names, 'note': 'Their full descriptions are in your tool list from the next step on.'}

    def add_tool(self, schema, handler, *, permission=None):
        """permission: None (the extension owns its policy), 'write', 'command' or 'web' (same allow flag or
        approval dialog as the builtins of that kind)."""
        if permission not in (None, 'write', 'command', 'web'):
            raise ValueError('Invalid tool permission')
        try:
            name = schema['function']['name']
            parameters = schema['function']['parameters']
        except (KeyError, TypeError):
            raise ValueError('Invalid tool schema')
        if (schema.get('type') != 'function' or not isinstance(name, str) or not name
                or parameters.get('type') != 'object' or not callable(handler) or name in self._tools):
            raise ValueError('Invalid or duplicate tool registration')
        self._tools[name] = (copy.deepcopy(schema), handler)
        if permission is not None:
            self._permissions[name] = permission

    def _managed_guard(self):
        if self._managed_layout is not None:
            self._managed_layout.validate();self._managed_layout.contains(self.root);self._managed_layout.contains(self.artifacts)

    def execute(self, name, arguments, *, _autonomy=None):
        try:
            if _autonomy is not None:
                from .autonomy import _Authorization
                if type(_autonomy) is not _Authorization:
                    raise ToolError('permission_denied', 'Invalid auto-edit authorization')
            self._managed_guard()
            if not isinstance(name, str) or name not in self._tools:
                raise ToolError('unknown_tool', 'Unknown tool')
            schema, handler = self._tools[name]
            if name in ('run_command', 'start_command') and isinstance(arguments, dict):
                command_line(arguments)
            if isinstance(arguments, dict):
                repaired = repair_arguments(arguments, schema['function']['parameters'])
                if repaired != arguments:
                    arguments.clear()
                    arguments.update(repaired)
            _validate(arguments, schema['function']['parameters'])
            if name in ('edit_file', 'write_file', 'multi_edit'):
                _tool_markup_check(arguments)
            if self.cancel_event.is_set():
                raise ToolError('cancelled', 'Tool execution cancelled')
            kind = self._permissions.get(name)
            rules = getattr(self, 'permission_rules', None)   # the person's rules by pattern (permission_rules.py)
            verdict = rules.decide(name, kind, copy.deepcopy(arguments), self.root) if rules is not None else None
            if verdict is not None and verdict.action == 'deny':
                raise ToolError('permission_denied', verdict.refusal())
            from .secure import gate as _secure_gate
            guard, guard_reason = _secure_gate(self, name, kind, arguments)
            if guard == 'block':
                raise ToolError('permission_denied', 'SECURE: refused — ' + guard_reason + '. This is never done under '
                                '/secure: do not try another way; tell the person what you wanted and why, they decide.')
            if guard == 'ask' and kind is not None and (verdict is None or verdict.action != 'deny'):
                from .permission_modes import ASKING
                allowed = False
                if self.approve is not None:
                    with self._approval_lock:
                        if self.cancel_event.is_set():
                            raise ToolError('cancelled', 'Tool execution cancelled')
                        ASKING.by_rule = True        # even YOLO+ asks (SECURE)
                        try:
                            allowed = self.approve(name, copy.deepcopy(arguments)) is True
                        finally:
                            ASKING.by_rule = False
                if not allowed:
                    raise ToolError('permission_denied', 'SECURE: the person did not allow it — ' + guard_reason)
                kind = None
                verdict = None
            if verdict is not None and verdict.action == 'ask':
                # Asks in every mode: the mode, auto-edit grants and «до конца сессии» answers do not apply.
                allowed = False
                if self.approve is not None:
                    from .permission_modes import ASKING
                    with self._approval_lock:
                        if self.cancel_event.is_set():
                            raise ToolError('cancelled', 'Tool execution cancelled')
                        ASKING.by_rule = True        # even YOLO+ shows this question (the person's own rule)
                        try:
                            allowed = self.approve(name, copy.deepcopy(arguments)) is True
                        finally:
                            ASKING.by_rule = False
                        if self.cancel_event.is_set():
                            raise ToolError('cancelled', 'Tool execution cancelled')
                if not allowed:
                    raise ToolError('permission_denied', 'Explicit permission required for ' + name +
                                    ' (правило «' + verdict.rule + '» всегда спрашивает)')
                kind = None    # answered: the checks below must not ask a second time
            if kind is not None:
                allowed = {'write': self.allow_write, 'command': self.allow_command, 'web': self.allow_web}[kind]
                ruled = False
                if verdict is not None and verdict.action == 'allow' and _autonomy is None:
                    from .permission_modes import rule_may_allow
                    ruled = rule_may_allow(self, name, kind, copy.deepcopy(arguments)) is True
                if ruled:
                    allowed = True       # the person's own «allow» rule, past the hard checks
                elif self.permission_gate is not None and kind != 'web' and _autonomy is None:
                    # The person's current mode replaces the launch flags; False means: ask.
                    allowed = self.permission_gate.auto_approves(self, name, kind, copy.deepcopy(arguments)) is True
                elif self.permission_gate is not None and kind == 'web' and not allowed and _autonomy is None:
                    # Web keeps its own flag; YOLO+ adds it (the address checks of web_tools still apply).
                    allowed = self.permission_gate.auto_approves(self, name, kind, copy.deepcopy(arguments)) is True
                if not allowed and _autonomy is not None:
                    from .autonomy import _Authorization
                    if type(_autonomy) is not _Authorization:
                        raise ToolError('permission_denied', 'Invalid auto-edit authorization')
                    allowed = _autonomy.authorize(self,name,arguments) is True
                if not allowed and self.approve is not None:
                    with self._approval_lock:
                        if self.cancel_event.is_set():
                            raise ToolError('cancelled', 'Tool execution cancelled')
                        allowed = self.approve(name, copy.deepcopy(arguments)) is True
                        if self.cancel_event.is_set():
                            raise ToolError('cancelled', 'Tool execution cancelled')
                if not allowed:
                    raise ToolError('permission_denied', 'Explicit permission required for ' + name)
            if self.cancel_event.is_set():
                raise ToolError('cancelled', 'Tool execution cancelled')
            self._managed_guard()
            if _autonomy is not None:
                _autonomy.revalidate(self,name,arguments)
            hooks = getattr(self, 'effect_hooks', None)   # the person's hooks (hooks.py)
            if hooks is not None:
                veto = hooks.before_tool(name, copy.deepcopy(arguments))
                if veto:
                    raise ToolError('hook_vetoed', veto)
            snapshots = getattr(self, 'snapshots', None)   # a backup of the project before the task's first change
            if snapshots is not None and self._permissions.get(name) in ('write', 'command'):
                snapshots.before_change(name)
            if _autonomy is None:
                result = handler(arguments)
                self._managed_guard()
            else:
                try:
                    result = handler(arguments)
                    self._managed_guard()
                    _autonomy.verify_effect(self,name,arguments)
                except Exception:
                    raise ToolOutcomeUncertain('Auto-edit outcome requires inspection; do not replay') from None
            if self.diagnostics is not None and isinstance(result, dict):
                from .diagnostics import attach
                attach(self, name, result)
            if isinstance(result, str):
                # Extensions own their semantics and permissions, but must return JSON.
                json.loads(result)
            else:
                result = _dumps(dict(ok=True, **result))
            result = hooks.after_tool(name, arguments, result) if hooks is not None else result
            from .secure import mark as _secure_mark
            return _secure_mark(name, result)          # /secure: instruction-like text in the result is flagged
        except ToolOutcomeUncertain:
            raise
        except ToolError as exc:
            error = {'code': exc.code, 'message': str(exc)}
        except FileNotFoundError:
            # A friend's review (OpenCode): a path that is not there comes back with the nearest real ones.
            asked = arguments.get('path') if isinstance(arguments, dict) else None
            near = self._similar_paths(asked) if isinstance(asked, str) else []
            error = {'code': 'not_found', 'message': 'No such file: %s.' % asked + (
                ' Similar paths in the project: ' + ', '.join(near) + '.' if near else
                ' Use list_files or search_files to find the right path.')}
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            error = {'code': 'tool_error', 'message': str(exc)[:1024]}
        except Exception:
            error = {'code': 'tool_error', 'message': 'Tool handler failed'}
        if error['code'] == 'invalid_arguments':
            try:
                sent = json.dumps(arguments, ensure_ascii=False)
            except (TypeError, ValueError):
                sent = str(arguments)
            error['message'] = 'Invalid arguments for tool "%s": %s. Arguments provided: %s. Update the arguments ' \
                'and call the tool again.' % (name, error['message'], sent[:1500])
        elif error['code'] == 'unknown_tool':
            error['message'] = 'No tool named "%s" is available. %s' % (name, unknown_tool_hint(name, self._tools))
        result = {'ok': False, 'error': error}
        if error['code'] == 'cancelled':
            result['status'] = 'cancelled'
        return _dumps(result)           # UTF-8 as the successful results: a hint in Cyrillic can be copied back

    def _excluded(self, path):
        if any(part in EXCLUDED for part in path.relative_to(self.root).parts):
            return True
        if self.artifacts is not None and self.artifacts != self.root and _under(self.artifacts, self.root):
            if _under(path, self.artifacts):
                return True
        return self._artifact_dir is not None and _under(path, self._artifact_dir)

    def _path(self, value='.'):
        relative = Path(value)
        if relative.is_absolute():
            # Models often repeat the project root they were shown. An absolute path that is lexically inside
            # the root names the same file as its relative form and goes through every check below.
            try:
                relative = relative.relative_to(self.root)
            except ValueError:
                raise ToolError('invalid_path', 'Path must be relative to project root without traversal')
        if '..' in relative.parts:
            raise ToolError('invalid_path', 'Path must be relative to project root without traversal')
        lexical = self.root / relative
        path = lexical.resolve()
        if not _under(path, self.root):
            raise ToolError('outside_root', 'Path resolves outside project root')
        if self._excluded(lexical) or self._excluded(path):
            raise ToolError('excluded_path', 'Private/runtime path is excluded')
        if self._managed_layout is not None:
            self._managed_layout.contains(path)
            if path!=lexical.absolute():raise ToolError('invalid_path','Managed copies do not follow project symlinks')
            if path.is_file() and path.stat().st_nlink!=1:raise ToolError('invalid_path','Managed copies do not use linked files')
        return path

    @contextmanager
    def _parent(self, path):
        """On POSIX, hold each directory without following swapped symlinks."""
        if platform_compat.IS_WINDOWS:
            # No directory descriptors: refuse symlinked/junction ancestors by path (a race stays possible).
            self._windows_parents_plain(path)
            yield None
            return
        flags = os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW
        fd = os.open(str(self.root), flags)
        try:
            for part in path.parent.relative_to(self.root).parts:
                new_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new_fd
            yield fd
        finally:
            os.close(fd)

    def _make_parents(self, path):
        """Create the missing directories above a new file, one level at a time under held directory
        descriptors (no symlink is followed). Plain local projects only."""
        if self._managed_layout is not None:
            return 0
        if platform_compat.IS_WINDOWS:
            return self._windows_make_parents(path)
        parts = path.parent.relative_to(self.root).parts
        if len(parts) > 32:
            raise ToolError('invalid_path', 'Path is too deep')
        flags = os.O_RDONLY | platform_compat.O_DIRECTORY | platform_compat.O_NOFOLLOW
        fd = os.open(str(self.root), flags)
        created = 0
        try:
            for part in parts:
                try:
                    os.mkdir(part, 0o777, dir_fd=fd)   # the process umask applies, as for mkdir(1)
                    created += 1
                except FileExistsError:
                    pass
                new_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = new_fd
        finally:
            os.close(fd)
        return created

    def _windows_parents_plain(self, path):
        current = self.root
        for part in path.parent.relative_to(self.root).parts:
            current = current / part
            if platform_compat.is_link_like(current):
                raise ToolError('invalid_path', 'Path goes through a symlink or junction')

    def _windows_make_parents(self, path):
        parts = path.parent.relative_to(self.root).parts
        if len(parts) > 32:
            raise ToolError('invalid_path', 'Path is too deep')
        current, created = self.root, 0
        for part in parts:
            current = current / part
            if platform_compat.is_link_like(current):
                raise ToolError('invalid_path', 'Path goes through a symlink or junction')
            try:
                os.mkdir(current)
                created += 1
            except FileExistsError:
                if not current.is_dir():
                    raise ToolError('invalid_path', 'A parent path is not a directory')
        return created

    def _read(self, path, *, budget=None):
        if budget is not None and budget['remaining'] <= 0:
            raise ToolError('scan_limit', 'Search byte budget exhausted')
        with self._parent(path) as fd:
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY | getattr(os, 'O_NONBLOCK', 0)
            handle = os.open(path.name if fd is not None else str(path), flags, dir_fd=fd)
            with os.fdopen(handle, 'rb', buffering=0) as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ToolError('not_file', 'Expected regular file')
                limit = MAX_FILE_BYTES + 1
                if budget is not None:
                    limit = min(limit, budget['remaining'])
                    if limit <= 0:
                        raise ToolError('scan_limit', 'Search byte budget exhausted')
                raw = stream.read(limit)
                if budget is not None:
                    budget['remaining'] -= len(raw)
                    if (len(raw) == limit and limit <= MAX_FILE_BYTES
                            and os.fstat(stream.fileno()).st_size > len(raw)):
                        raise ToolError('scan_limit', 'Search byte budget exhausted')
        if len(raw) > MAX_FILE_BYTES:
            raise ToolError('file_too_large', 'File exceeds 1 MiB limit')
        if b'\x00' in raw:
            raise ToolError('binary_file', 'File is not UTF-8 text')
        try:
            return raw.decode('utf-8')
        except UnicodeError:
            raise ToolError('binary_file', 'File is not UTF-8 text')

    def _relative(self, path):
        return path.relative_to(self.root).as_posix()

    def _similar_paths(self, asked, limit=3, scan=3000):
        """Up to ``limit`` project files whose path or name is close to ``asked`` (bounded walk, private paths skipped)."""
        try:
            wanted = Path(asked).as_posix().lstrip('./')
            base = Path(wanted).name.lower()
            found, seen = [], 0
            for folder, dirs, files in os.walk(self.root):
                dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in ('node_modules', '__pycache__', 'target', 'dist', 'build')
                                 and not self._excluded(Path(folder) / d))
                for name in sorted(files):
                    seen += 1
                    if seen > scan:
                        break
                    full = Path(folder) / name
                    if self._excluded(full):
                        continue
                    found.append(full.relative_to(self.root).as_posix())
                if seen > scan:
                    break
            by_path = difflib.get_close_matches(wanted, found, n=limit, cutoff=0.6)
            names = {}
            for item in found:
                names.setdefault(Path(item).name.lower(), []).append(item)
            by_name = [p for n in difflib.get_close_matches(base, list(names), n=limit, cutoff=0.7) for p in names[n]]
            out = []
            for item in by_path + by_name:
                if item not in out and item != wanted:
                    out.append(item)
            return out[:limit]
        except Exception:  # noqa: BLE001 - a hint, never a reason for the call to fail differently
            return []

    def _read_file(self, args):
        path = self._path(args['path'])
        text = self._read(path)
        relative = self._relative(path)
        extra = {}
        if 'start_line' in args or 'max_lines' in args:
            lines = text.splitlines(keepends=True)
            first = min(args.get('start_line', 1), len(lines) + 1)
            last = min(len(lines), first - 1 + args.get('max_lines', 100000))
            text = ''.join(lines[first - 1:last])
            extra = {'start_line': first, 'end_line': last, 'total_lines': len(lines)}
        # The model receives JSON: escaping controls/non-ASCII also costs bytes.
        low, high = 0, min(len(text), MAX_TEXT_BYTES)
        while low < high:
            middle = (low + high + 1) // 2
            result = {'path': relative, 'content': text[:middle], 'truncated': middle < len(text), **extra}
            size = len(_dumps(dict(ok=True, **result)).encode('utf-8'))
            if size <= MAX_TEXT_BYTES:
                low = middle
            else:
                high = middle - 1
        if extra and low < len(text):
            extra['end_line'] = extra['start_line'] + text[:low].count('\n') - 1
        if low < len(text):          # where to go on from (6.12, OpenCode): not a guess for a small model
            extra['continue_with'] = {'start_line': extra.get('start_line', 1) + text[:low].count('\n')}
        found = self._folder_guidance(path)
        if found:
            extra['folder_instructions'] = found
        return {'path': relative, 'content': text[:low], 'truncated': low < len(text), **extra}

    def _folder_guidance(self, path):
        """AGENTS.md / CLAUDE.md of the folders between the project root and a file just read, each once a session
        (6.12, OpenCode: the rules of frontend/ or services/api/ reach the model when it works there). The root's own
        file is in the system prompt already."""
        shown = self.__dict__.setdefault('_guidance_shown', set())
        found = {}
        try:
            folder = path.parent.resolve()
            root = self.root.resolve()
            chain = []
            while folder != root and root in folder.parents:
                chain.append(folder)
                folder = folder.parent
        except OSError:
            return found
        for folder in reversed(chain):
            for name in ('AGENTS.md', 'CLAUDE.md'):
                candidate = folder / name
                key = str(candidate)
                if key in shown:
                    break
                try:
                    if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > 256 * 1024:
                        continue
                    text = candidate.read_text(encoding='utf-8', errors='replace').strip()
                except OSError:
                    continue
                shown.add(key)
                if text:
                    found[self._relative(candidate)] = text[:6000] + ('\n[truncated]' if len(text) > 6000 else '')
                break
        return found

    @staticmethod
    def _update_plan(args):
        allowed = ('pending', 'in_progress', 'done')
        if any(step['status'] not in allowed for step in args['steps']):
            raise ToolError('invalid_arguments', 'status must be pending, in_progress or done')
        done = sum(step['status'] == 'done' for step in args['steps'])
        return {'steps': len(args['steps']), 'done': done}

    def _glob_match(self, path, pattern):
        relative = self._relative(path)
        if fnmatch.fnmatchcase(relative, pattern) or fnmatch.fnmatchcase(path.name, pattern):
            return True
        # '**/' means zero or more directories: '**/*' must also see files in the project root and
        # 'src/**/*.py' files directly in src/ (fnmatch alone needs at least one '/').
        if '**/' in pattern:
            collapsed = pattern.replace('**/', '')
            return fnmatch.fnmatchcase(relative, collapsed) or (
                '/' not in collapsed and fnmatch.fnmatchcase(path.name, collapsed))
        return False

    @staticmethod
    def _fingerprint(info):
        # Metadata token: bounded cost regardless of file size. Not a content digest.
        fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        return hashlib.sha256(repr(fields).encode('ascii')).hexdigest()

    def _read_file_chunk(self, args):
        path = self._path(args['path'])
        offset = args.get('offset_bytes', 0)
        limit = args.get('limit_bytes', 4096)
        with self._parent(path) as fd:
            name = path.name if fd is not None else str(path)
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY | getattr(os, 'O_NONBLOCK', 0)
            handle = os.open(name, flags, dir_fd=fd)
            with os.fdopen(handle, 'rb', buffering=0) as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ToolError('not_file', 'Expected regular file')
                metadata = self._fingerprint(before)
                if offset > before.st_size:
                    raise ToolError('invalid_range', 'Offset is beyond end of file')
                content_bound = before.st_size <= MAX_CONTENT_FINGERPRINT_BYTES
                if args.get('require_content_fingerprint', False) and not content_bound:
                    raise ToolError('content_fingerprint_unavailable',
                                    'File exceeds bounded content fingerprint limit; no chunk returned')
                if content_bound:
                    # Hash and return bytes from the same bounded read, not two independent reads.
                    # A full-file digest is never silently attempted for arbitrarily large files.
                    captured = stream.read(before.st_size)
                    if len(captured) != before.st_size:
                        raise ToolError('file_changed', 'File changed while reading; restart at offset zero')
                    fingerprint = hashlib.sha256(b'content-stat-v2\0' + metadata.encode('ascii')
                                                 + captured).hexdigest()
                    fingerprint_kind = 'content-stat-v2'
                    raw = captured[offset:offset + limit]
                else:
                    fingerprint = metadata
                    fingerprint_kind = 'stat-v1'
                    if args.get('expected_fingerprint', fingerprint) != fingerprint:
                        raise ToolError('file_changed', 'File metadata changed; restart reading at offset zero')
                    stream.seek(offset)
                    raw = stream.read(min(limit, before.st_size - offset))
                if args.get('expected_fingerprint', fingerprint) != fingerprint:
                    raise ToolError('file_changed', 'File or fingerprint version changed; restart reading at offset zero')
                if raw and 0x80 <= raw[0] <= 0xbf:
                    raise ToolError('invalid_range', 'Offset is not a UTF-8 character boundary')
                if b'\x00' in raw:
                    raise ToolError('binary_file', 'Chunk is not UTF-8 text')
                try:
                    decoder = codecs.getincrementaldecoder('utf-8')('strict')
                    text = decoder.decode(raw, final=offset + len(raw) == before.st_size)
                except UnicodeError:
                    raise ToolError('binary_file', 'Chunk is not UTF-8 text')
                if not text and offset < before.st_size:
                    raise ToolError('invalid_range', 'limit_bytes is too small for the next UTF-8 character')
                after = os.fstat(stream.fileno())
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (self._fingerprint(after) != metadata or self._fingerprint(current) != metadata):
                    raise ToolError('file_changed', 'File changed while reading; restart reading at offset zero')
        relative = self._relative(path)

        def result(count):
            content = text[:count]
            consumed = len(content.encode('utf-8'))
            next_offset = offset + consumed
            eof = next_offset == before.st_size
            return dict(path=relative, content=content, offset_bytes=offset, bytes_read=consumed,
                        next_offset=next_offset, total_bytes=before.st_size, eof=eof,
                        fingerprint=fingerprint, fingerprint_kind=fingerprint_kind,
                        truncated=not eof, limit_reason=('output_limit' if count < len(text)
                                                       else 'byte_limit' if not eof else None))

        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if len(_dumps(dict(ok=True, **result(middle))).encode('utf-8')) <= MAX_TEXT_BYTES:
                low = middle
            else:
                high = middle - 1
        final = result(low)
        if ((text and low == 0)
                or len(_dumps(dict(ok=True, **final)).encode('utf-8')) > MAX_TEXT_BYTES):
            raise ToolError('output_limit', 'Metadata leaves insufficient space for a bounded response')
        return final

    def _files(self, path, limit=MAX_SCAN_FILES):
        if path.is_file():
            yield path
            return
        if not path.is_dir():
            raise ToolError('not_found', 'Directory does not exist')
        count = 0
        for directory, dirs, files in os.walk(str(path), followlinks=False):
            here = Path(directory)
            count += len(dirs)
            if count > limit:
                raise ToolError('scan_limit', 'Project scan exceeds entry limit; use a narrower path')
            dirs[:] = sorted(name for name in dirs if not (here / name).is_symlink()
                             and not self._excluded(here / name))
            for name in sorted(files):
                candidate = here / name
                if self._excluded(candidate) or candidate.is_symlink():
                    continue
                count += 1
                if count > limit:
                    raise ToolError('scan_limit', 'Project scan exceeds file limit; use a narrower path')
                yield candidate

    # ------------------------------------------------------------------ huge projects (29.11 audit)
    # The walk below stops at MAX_SCAN_FILES entries and reads at most MAX_SCAN_BYTES: a monorepo with 100k+ files
    # could not be listed or searched at all. When ripgrep (or git, in a repository) is there, it does the walking:
    # it skips what .gitignore skips, reads nothing twice and stops at the caps; every path it returns still goes
    # through the same exclusions, symlink and glob checks as the walk.

    def _fast_tool(self):
        import shutil
        if shutil.which('rg'):
            return 'rg'
        if shutil.which('git') and (self.root / '.git').exists():
            return 'git'
        return None

    def _fast_run(self, argv, deadline):
        process = subprocess.Popen(argv, cwd=str(self.root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL)
        chunks, size = [], 0
        try:
            while True:
                if time.monotonic() > deadline or self.cancel_event.is_set():
                    break
                chunk = process.stdout.read1(65536) if hasattr(process.stdout, 'read1') else process.stdout.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_CAPTURE_BYTES:
                    break
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        return b''.join(chunks)

    def _fast_accept(self, relative, pattern):
        """A path a fast tool returned, through the same checks as the walk (None when it does not pass)."""
        try:
            path = self.root / relative
            if '..' in Path(relative).parts or Path(relative).is_absolute():
                return None
            if self._excluded(path) or any(platform_compat.is_link_like(parent) for parent in [path, *path.parents]
                                           if _under(parent, self.root) and parent != self.root):
                return None
        except (ValueError, OSError):
            return None
        if pattern is not None and not self._glob_match(path, pattern):
            return None
        return path

    def _fast_list(self, start, pattern):
        tool = self._fast_tool()
        if tool is None:
            return None
        where = self._relative(start) if start != self.root else '.'
        argv = (['rg', '--files', '--no-messages', '--', where] if tool == 'rg' else
                ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', where])
        raw = self._fast_run(argv, time.monotonic() + 20)
        names = raw.split(b'\0') if tool == 'git' else raw.splitlines()
        files, budget, truncated = [], 0, False
        for name in names:
            relative = name.decode('utf-8', 'replace').strip()
            if not relative or self._fast_accept(relative, pattern) is None:
                continue
            budget += len(json.dumps(relative)) + 2
            if len(files) >= 500 or budget > MAX_TEXT_BYTES:
                truncated = True
                break
            files.append(relative)
        return {'paths': sorted(files), 'truncated': truncated, 'via': tool}

    def _fast_search(self, start, args, pattern):
        tool = self._fast_tool()
        if tool is None:
            return None
        where = self._relative(start) if start != self.root else '.'
        query = args['query']
        if tool == 'rg':
            argv = ['rg', '--null', '--line-number', '--no-heading', '--color', 'never', '--no-messages',
                    '--max-columns', '2048', '--max-count', '20', '--max-filesize', str(MAX_FILE_BYTES)]
            argv += ['-i'] if args.get('ignore_case') else []
            argv += [] if args.get('regex') else ['-F']
            argv += ['-e', query, '--', where]
        else:
            argv = ['git', 'grep', '-n', '-z', '-I', '--untracked', '--max-count', '20']
            argv += ['-i'] if args.get('ignore_case') else []
            argv += ['-E'] if args.get('regex') else ['-F']
            argv += ['-e', query, '--', where]
        if args.get('regex'):
            self._matcher(args)                          # the same refusal of runaway patterns as the walk
        raw = self._fast_run(argv, time.monotonic() + 20)
        matches, budget = [], 0
        for line in raw.splitlines():
            parts = line.split(b'\0')
            if tool == 'rg' and len(parts) == 2 and b':' in parts[1]:
                number, _, text = parts[1].partition(b':')
                name = parts[0]
            elif tool == 'git' and len(parts) >= 3:
                name, number, text = parts[0], parts[1], b'\0'.join(parts[2:])
            else:
                continue
            relative = name.decode('utf-8', 'replace')
            if relative.startswith('./'):
                relative = relative[2:]
            if not number.isdigit() or self._fast_accept(relative, pattern) is None:
                continue
            snippet = text[:2048].decode('utf-8', errors='ignore')
            record = {'path': relative, 'line': int(number), 'text': snippet}
            budget += len(json.dumps(record))
            if len(matches) >= 100 or budget > MAX_TEXT_BYTES:
                return {'matches': matches, 'truncated': True, 'via': tool}
            matches.append(record)
        return {'matches': matches, 'truncated': len(raw) > MAX_CAPTURE_BYTES, 'via': tool}

    def _list_files(self, args):
        try:
            return self._list_walk(args)
        except ToolError as exc:
            if exc.code != 'scan_limit':
                raise
            fast = self._fast_list(self._path(args.get('path', '.')), args.get('glob'))
            if fast is None:
                raise
            return fast

    def _list_walk(self, args):
        files = []
        truncated = False
        budget = 0
        pattern = args.get('glob')
        for path in self._files(self._path(args.get('path', '.'))):
            if pattern is not None and not self._glob_match(path, pattern):
                continue
            relative = self._relative(path)
            budget += len(json.dumps(relative)) + 2
            if len(files) >= 500 or budget > MAX_TEXT_BYTES:
                truncated = True
                break
            files.append(relative)
        return {'paths': sorted(files), 'truncated': truncated}

    @staticmethod
    def _matcher(args):
        query = args['query']
        if not args.get('regex'):
            if args.get('ignore_case'):
                folded = query.casefold()
                return lambda line: folded in line.casefold()
            return lambda line: query in line
        # A model-written pattern must not hang the agent: bounded length, no nested quantifiers,
        # bounded line length and a wall-clock budget in the caller.
        if len(query) > 256 or re.search(r'\([^()]*[+*][^()]*\)\s*[+*{]', query):
            raise ToolError('invalid_arguments', 'Regex is too long or has nested quantifiers; simplify it')
        try:
            pattern = re.compile(query, re.IGNORECASE if args.get('ignore_case') else 0)
        except re.error as exc:
            raise ToolError('invalid_arguments', 'Invalid regular expression: ' + str(exc)[:120])
        return lambda line: pattern.search(line[:2048]) is not None

    def _search_files(self, args):
        start = self._path(args.get('path', '.'))
        if start.is_dir() and self._fast_tool() is not None:
            fast = self._fast_search(start, args, args.get('glob'))
            if fast is not None:
                return fast
        return self._search_walk(args)

    def _search_walk(self, args):
        matches = []
        budget = 0
        scan_budget = {'remaining': MAX_SCAN_BYTES}
        matcher = self._matcher(args)
        pattern = args.get('glob')
        deadline = time.monotonic() + 20
        # Without ripgrep (often absent on macOS and Windows) or git, a big project is still searched: the time and
        # byte budgets bound the walk, and what was found so far comes back marked truncated.
        walk = self._files(self._path(args.get('path', '.')), limit=MAX_SEARCH_WALK)
        while True:
            try:
                path = next(walk)
            except StopIteration:
                break
            except ToolError as exc:
                if exc.code == 'scan_limit':
                    return {'matches': matches, 'truncated': True}
                raise
            if pattern is not None and not self._glob_match(path, pattern):
                continue
            if time.monotonic() > deadline or self.cancel_event.is_set():
                return {'matches': matches, 'truncated': True}
            try:
                text = self._read(path, budget=scan_budget)
            except ToolError as exc:
                if exc.code == 'scan_limit':
                    return {'matches': matches, 'truncated': True}
                continue
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if matcher(line):
                    snippet = line.encode('utf-8')[:2048].decode('utf-8', errors='ignore')
                    record = {'path': self._relative(path), 'line': number, 'text': snippet}
                    budget += len(json.dumps(record))
                    if len(matches) >= 100 or budget > MAX_TEXT_BYTES:
                        return {'matches': matches, 'truncated': True}
                    matches.append(record)
        return {'matches': matches, 'truncated': False}

    def _write_file(self, args):
        path = self._path(args['path'])
        data = args['content'].encode('utf-8')
        if len(data) > MAX_FILE_BYTES:
            raise ToolError('file_too_large', 'Content exceeds 1 MiB limit')
        if os.path.lexists(str(self.root / args['path'])):
            if args.get('overwrite') is not True:
                raise ToolError('already_exists', 'Create-only write refuses existing path')
            # Same atomic, identity-checked replacement as edit_file; the previous text must be readable.
            previous = self._read(path)
            self._replace_content(path, previous, data)
            return {'path': self._relative(path), 'bytes_written': len(data), 'overwritten': True,
                    'previous_bytes': len(previous.encode('utf-8'))}
        made = self._make_parents(path) if not path.parent.is_dir() else 0
        with self._parent(path) as fd:
            try:
                handle = os.open(path.name if fd is not None else str(path),
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY,
                                 0o600, dir_fd=fd)
            except FileExistsError:
                raise ToolError('already_exists', 'Create-only write refuses existing path')
            with os.fdopen(handle, 'wb') as stream:
                stream.write(data)
        result = {'path': self._relative(path), 'bytes_written': len(data)}
        if made:
            result['directories_created'] = made
        return result

    def _edit_file(self, args):
        from . import edit_match
        path = self._path(args['path'])
        text = self._read(path)
        count = text.count(args['old_text'])
        how = 'exact'
        if args.get('replace_all') is True:
            if count < 1:
                raise ToolError('no_match', edit_match.no_match_message(text, args['old_text']))
            data = text.replace(args['old_text'], args['new_text']).encode('utf-8')
        else:
            if count > 1:
                raise ToolError('non_unique_match', edit_match.non_unique_message(text, args['old_text'], count))
            changed, how = edit_match.replace(text, args['old_text'], args['new_text'])
            if changed is None:
                raise ToolError('no_match', edit_match.no_match_message(text, args['old_text']))
            data = changed.encode('utf-8')
        if len(data) > MAX_FILE_BYTES:
            raise ToolError('file_too_large', 'Edited content exceeds 1 MiB limit')
        self._replace_content(path, text, data)
        result = {'path': self._relative(path), 'bytes_written': len(data)}
        if args.get('replace_all') is True:
            result['replacements'] = count
        if how != 'exact':
            result['matched'] = 'ignoring ' + how + ' (old_text differed only in ' + how + '; new_text adapted)'
        return result

    def _multi_edit(self, args):
        path = self._path(args['path'])
        text = self._read(path)
        new, replacements, matched = apply_edits(text, args['edits'])
        data = new.encode('utf-8')
        if len(data) > MAX_FILE_BYTES:
            raise ToolError('file_too_large', 'Edited content exceeds 1 MiB limit')
        self._replace_content(path, text, data)
        result = {'path': self._relative(path), 'bytes_written': len(data), 'edits': len(args['edits']),
                  'replacements': replacements}
        tolerant = ['edits[%d]: ignoring %s' % (number, how) for number, how in enumerate(matched, 1) if how != 'exact']
        if tolerant:
            result['matched'] = '; '.join(tolerant)
        return result

    def _replace_content(self, path, text, data):
        """Atomically replace a regular single-link file whose current content is exactly `text`."""
        with self._parent(path) as fd:
            name = path.name if fd is not None else str(path)
            temporary = '.unicore-edit-' + uuid.uuid4().hex
            temp_name = temporary if fd is not None else str(path.parent / temporary)
            created = False
            try:
                handle = os.open(name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY
                                 | getattr(os, 'O_NONBLOCK', 0), dir_fd=fd)
                with os.fdopen(handle, 'rb') as current:
                    original = os.fstat(current.fileno())
                    if not stat.S_ISREG(original.st_mode):
                        raise ToolError('not_file', 'Expected regular file')
                    if original.st_nlink != 1:
                        raise ToolError('multiple_links', 'Refusing to edit a file with multiple hard links')
                    expected = text.encode('utf-8')
                    if current.read(MAX_FILE_BYTES + 1) != expected:
                        raise ToolError('file_changed', 'File changed during edit')
                    handle = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                     | getattr(os, 'O_NOFOLLOW', 0) | platform_compat.O_BINARY, 0o600, dir_fd=fd)
                    created = True
                    with os.fdopen(handle, 'wb') as replacement:
                        replacement.write(data)
                        replacement.flush()
                        mode = stat.S_IMODE(original.st_mode) & 0o777
                        if hasattr(os, 'fchmod'):
                            platform_compat.fchmod(replacement.fileno(), mode)
                        else:
                            os.chmod(temp_name, mode)
                        os.fsync(replacement.fileno())
                    # Recheck content and identity immediately before replacement.
                    latest = os.fstat(current.fileno())
                    current.seek(0)
                    if ((latest.st_dev, latest.st_ino) != (original.st_dev, original.st_ino)
                            or current.read(MAX_FILE_BYTES + 1) != expected):
                        raise ToolError('file_changed', 'File changed during edit')
                latest = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (latest.st_dev, latest.st_ino) != (original.st_dev, original.st_ino):
                    raise ToolError('file_changed', 'File changed during edit')
                # Never write the old inode: even a raced external hardlink keeps
                # its previous contents. The replacement is private until ready.
                os.replace(temp_name, name, src_dir_fd=fd, dst_dir_fd=fd)
                created = False
            finally:
                if created:
                    os.unlink(temp_name, dir_fd=fd)

    def _capture_dir(self):
        with self._artifact_lock:
            if self._artifact_dir is None:
                if self.artifacts is not None:
                    self.artifacts.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._artifact_dir = Path(tempfile.mkdtemp(prefix='unicore-tools-',
                                          dir=str(self.artifacts) if self.artifacts is not None else None))
            return self._artifact_dir

    @staticmethod
    def _environment():
        # Allowlist avoids provider keys, tokens, proxy credentials and startup injection.
        return platform_compat.child_environment()

    @classmethod
    def _stop_quietly(cls, process):
        """_stop for the background cleanup after a stop: a failure there has nobody left to tell."""
        try:
            cls._stop(process)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _stop(process):
        if platform_compat.IS_WINDOWS:
            platform_compat.stop_group_windows(process)
            return
        if os.name == 'posix':
            def signal_group(sig):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # macOS can report EPERM for an exited, unreaped leader.
                    # Reap it, then prove group absence with a liveness probe.
                    # A still-existing/denied group remains a cleanup failure.
                    process.poll()
                    try:
                        os.killpg(process.pid, 0)
                    except ProcessLookupError:
                        return
                    except PermissionError:
                        pass
                    raise ToolError('cleanup_failed', 'Permission denied stopping process group')

            # Reap an already-exited leader before signaling its process group.
            process.poll()
            signal_group(signal.SIGTERM)
            grace_deadline = time.monotonic() + 0.1
            # Descendants may survive after their immediate parent exits.
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
            # Reaping the leader does not reap its children; allow the full
            # grace interval for descendants to exit and be reaped by the OS.
            time.sleep(max(0, grace_deadline - time.monotonic()))
            signal_group(signal.SIGKILL)
        else:
            raise ToolError('unsupported_platform', 'Command process-tree cleanup requires POSIX')
        process.wait(timeout=5)

    def _run_command(self, args):
        if os.name != 'posix' and not platform_compat.IS_WINDOWS:
            raise ToolError('unsupported_platform', 'run_command needs POSIX or Windows')
        cwd = self._path(args.get('cwd', '.'))
        if not cwd.is_dir():
            raise ToolError('invalid_path', 'Command cwd must be a project directory')
        if not args['argv'][0]:
            raise ToolError('invalid_arguments', 'Executable must not be empty')
        if self.cancel_event.is_set():
            return {'status': 'cancelled', 'exit_code': None, 'stdout': '', 'stderr': '', 'truncated': False}
        self.detach_event.clear()
        directory = self._capture_dir()
        captures = [tempfile.NamedTemporaryFile(prefix=label + '-', suffix='.log', dir=str(directory), delete=False)
                    for label in ('stdout', 'stderr')]
        for capture in captures:
            os.chmod(capture.name, 0o600)
        overflow = threading.Event()
        tail = self.live_output
        if tail is not None:
            tail.start()
        sizes = [0, 0]
        failures = []
        process = None
        threads = []
        status = 'completed'
        handed = {}                   # 'job': the background job the output goes to after a detach
        try:
            # A new session (POSIX) or process group + Job object (Windows); never a shell.
            try:
                process = platform_compat.start_group(args['argv'], cwd=str(cwd), env=self._environment(),
                                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                      stderr=subprocess.PIPE, shell=False)
            except FileNotFoundError:
                if not platform_compat.IS_WINDOWS:
                    raise
                raise ToolError('not_found', 'Program not found. On Windows, shell built-ins (dir, echo, type, '
                                'copy, del) need ["cmd", "/c", ...]; other programs must be on PATH')

            def drain(pipe, capture, index):
                try:
                    with pipe:
                        while True:
                            chunk = os.read(pipe.fileno(), 65536)
                            if not chunk:
                                break
                            remaining = MAX_CAPTURE_BYTES - sizes[index]
                            capture.write(chunk[:remaining])
                            sizes[index] += min(len(chunk), remaining)
                            if tail is not None:
                                tail.feed(chunk[:remaining])
                            job = handed.get('job')
                            if job is not None:
                                job.feed(chunk)          # in the background: every byte, the job keeps its own bound
                            if len(chunk) > remaining and job is None:
                                overflow.set()
                except OSError:
                    failures.append(index)
                finally:
                    capture.close()

            for index, pipe in enumerate((process.stdout, process.stderr)):
                thread = threading.Thread(target=drain, args=(pipe, captures[index], index), daemon=True)
                threads.append(thread)
                thread.start()
            deadline = time.monotonic() + args.get('timeout', 60)
            while True:
                if self.cancel_event.is_set():
                    status = 'cancelled'
                    break
                if self.detach_event.is_set() and self.background is not None and process.poll() is None:
                    try:
                        handed['job'] = self.background.adopt(args['argv'], process, threads, tail._data if tail is not None else b'',
                                                              args.get('timeout'))
                    except ToolError:
                        self.detach_event.clear()          # no room for one more background job: keep waiting
                    else:
                        handed['job'].cwd = cwd
                        status = 'backgrounded'
                        break
                if overflow.is_set():
                    status = 'output_limit'
                    break
                if time.monotonic() >= deadline:
                    # 6.12 (OpenCode): out of time is not the end of the work — still running, it goes on in the
                    # background (when there is room for one more job) and the model reads its output later
                    if self.background is not None and process.poll() is None:
                        try:
                            handed['job'] = self.background.adopt(args['argv'], process, threads,
                                                                  tail._data if tail is not None else b'', None)
                        except ToolError:
                            pass
                        else:
                            handed['job'].cwd = cwd
                            handed['timed'] = True
                            status = 'backgrounded'
                            break
                    status = 'timed_out'
                    break
                if process.poll() is not None and not any(thread.is_alive() for thread in threads):
                    break
                time.sleep(0.02)
        finally:
            if tail is not None:
                tail.stop()
            if status != 'backgrounded':      # handed over: the job owns the process and its readers now
                # A stop (Esc / Ctrl-C) answers at once (27.11: a command did not stop). Killing the group can take
                # long or never finish: a process waiting on the Windows disk under WSL cannot die until that I/O
                # returns, and a Windows program started from WSL, or a child that left the group (setsid), is not
                # in the group at all and keeps the output pipe open — the readers then waited 5 s each and the
                # stop looked dead. After a stop the cleanup goes on in the background and the result is returned
                # with the output so far; any other end keeps the strict cleanup below.
                stopping = status == 'cancelled'
                try:
                    # The process group outlives its leader. Always clean it,
                    # including exceptions raised after poll() reaped the leader.
                    if process is not None and stopping:
                        reaper = threading.Thread(target=self._stop_quietly, args=(process,), name='unicore-reap',
                                                  daemon=True)
                        reaper.start()
                        reaper.join(timeout=1.5)
                    elif process is not None:
                        self._stop(process)
                finally:
                    # Drain EOF after group termination before closing output files.
                    # A cleanup denial remains an error; never close a live writer's
                    # file underneath its capture thread (a reader still alive closes its own file when it ends).
                    for thread in threads:
                        if thread.ident is not None:
                            thread.join(timeout=0.3 if stopping else 5)
                    for index, capture in enumerate(captures):
                        active = index < len(threads) and threads[index].is_alive()
                        if not active and not capture.closed:
                            capture.close()
                if not stopping and any(thread.is_alive() for thread in threads):
                    raise ToolError('capture_failed', 'Output capture did not terminate')
                if failures:
                    raise ToolError('capture_failed', 'Could not capture process output')
        if status == 'backgrounded':
            job = handed['job']
            with job.changed:
                shown = bytes(job.buffer[-MAX_TAIL_BYTES:]).decode('utf-8', errors='replace')
            return {'status': 'backgrounded', 'exit_code': None, 'job_id': job.id, 'stdout': shown, 'stderr': '',
                    'truncated': False,
                    'note': (('The command did not finish in %s s, so it was moved to the background and keeps '
                              'running. ' % args.get('timeout', 60)) if handed.get('timed') else
                             'The person moved this command to the background; it keeps running. ') +
                            'Do not wait for it and do not start it again: read its output with command_output '
                            '(job_id), stop it with stop_command. Next time give it a larger timeout or use start_command.'}
        tails = []
        decode = (platform_compat.decode_output if platform_compat.IS_WINDOWS
                  else (lambda raw: raw.decode('utf-8', errors='replace')))
        for capture in captures:
            with open(capture.name, 'rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                if size <= MAX_TAIL_BYTES:
                    text = decode(stream.read(MAX_TAIL_BYTES))
                    tails.append(text.encode('utf-8')[-MAX_TAIL_BYTES:].decode('utf-8', errors='ignore'))
                    continue
                # A friend's review (OpenCode): the beginning and the end — what ran, and the error at the bottom.
                head_bytes = MAX_TAIL_BYTES // 5
                head = decode(stream.read(head_bytes)).encode('utf-8')[:head_bytes].decode('utf-8', errors='ignore')
                stream.seek(size - (MAX_TAIL_BYTES - head_bytes - 80))
                tail = decode(stream.read()).encode('utf-8')[-(MAX_TAIL_BYTES - head_bytes - 80):].decode('utf-8', errors='ignore')
                tails.append(head + '\n[… %d bytes of output omitted …]\n' % (size - head_bytes - len(tail.encode('utf-8'))) + tail)
        if status == 'completed' and process.returncode != 0:
            status = 'failed'
        return {'status': status, 'exit_code': process.returncode,
                'stdout': tails[0], 'stderr': tails[1],
                'stdout_path': captures[0].name, 'stderr_path': captures[1].name,
                'truncated': overflow.is_set() or any(size > MAX_TAIL_BYTES for size in sizes),
                'artifact_truncated': overflow.is_set()}
