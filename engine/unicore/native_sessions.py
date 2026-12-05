"""Read-only discovery and reading of other agents' saved sessions (Claude Code, Codex, OpenCode, Hermes).

Boundaries: files are only opened for reading (O_RDONLY, SQLite `mode=ro`), the other tools are never run,
nothing is written next to their files. The stores below are NOT documented contracts and change between
versions; every reader is defensive and refuses with a Russian message naming the file when the shape is not
recognised. Output goes through context_import.preview_records (sanitising, limits, untrusted labelling).

Assumed on-disk formats (written from public knowledge of these tools, NOT checked against real installations):
- Claude Code 1.x/2.x: $CLAUDE_CONFIG_DIR or ~/.claude / projects / <cwd with every non [A-Za-z0-9] char as '-'> /
  <session-uuid>.jsonl. One JSON record per line: {type: user|assistant|system|summary|custom-title|...,
  uuid, parentUuid, logicalParentUuid (compact_boundary), isSidechain, isMeta, isCompactSummary, cwd,
  timestamp, message: {role, content: str | [{type: text|thinking|tool_use|tool_result|image, ...}]}}.
  Branch-bearing: the active conversation is the parentUuid chain from the newest non-sidechain leaf.
- Codex CLI (rust, 0.2x-0.5x): $CODEX_HOME or ~/.codex / sessions / YYYY / MM / DD / rollout-<ts>-<uuid>.jsonl.
  Line 1 {type: session_meta, payload: {id, cwd, cli_version, ...}}; then {type: response_item, payload:
  {type: message|reasoning|function_call|function_call_output|..., role, content: [{type: input_text|
  output_text|input_image, text}]}}, {type: event_msg|turn_context, ...}, {type: compacted, payload: {message}}.
  Legacy (early 2025): line 1 {id, timestamp, instructions} and bare items; cwd only inside
  <environment_context><cwd>…</cwd>.
- OpenCode (sst, 0.x JSON storage): $XDG_DATA_HOME or ~/.local/share / opencode / storage / session / <projectID> /
  ses_*.json {id, directory, title, parentID?, time: {created, updated}}; message / <sessionID> / msg_*.json
  {id, role, time: {created}, summary?}; part / <messageID> / prt_*.json {type: text|reasoning|tool|file|...,
  text, synthetic?}. Older nesting storage/session/{info,message,part}/... is accepted too. A newer SQLite
  store (*.db with session/message/part tables) is read by column/JSON introspection when present.
- Hermes Agent (NousResearch): $HERMES_HOME or ~/.hermes / state.db (SQLite): sessions(id, title?, started_at,
  ..., cwd-like column if any), messages(id, session_id, role, content, tool_calls?, timestamp, active?,
  compacted?). Schema is introspected at runtime. Also sessions/*.jsonl (one session object with messages, or
  one message object per line). Sessions without a recorded folder match no project (shown in /import all).
"""
from . import platform_compat
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
import time

from .context_import import ContextImportError, MAX_CHARS, MAX_MESSAGES, _sanitize, preview_records

SOURCES = {'claude-code': 'Claude Code', 'codex': 'Codex', 'opencode': 'OpenCode', 'hermes': 'Hermes',
           'host': 'HOST [unicore]',
           'unicore': '[unicore] · другая модель'}   # a session of this very state made on another model (navigation_ui)
LIST_LIMIT = 30
NATIVE_MAX_BYTES = 64 * 1024 * 1024     # one native session file
LINE_MAX = 8 * 1024 * 1024              # one JSONL record; larger records are skipped and counted
HEAD_BYTES = 64 * 1024                  # discovery reads heads/tails only
HEAD_RETRY = 1024 * 1024               # once more when the first records are larger (Codex base_instructions)
TAIL_BYTES = 64 * 1024
COUNT_MAX_BYTES = 4 * 1024 * 1024       # approximate counts only for files up to this size
SCAN_FILES = 1500                       # newest candidate files inspected per source
TEXT_LIMIT = MAX_CHARS                  # per message kept in memory before the preview
MAX_RECORDS = 200000


class NativeImportError(ContextImportError):
    pass


@dataclass(frozen=True)
class NativeSession:
    source: str          # key of SOURCES
    key: str             # unique picker key
    kind: str            # reader: claude-jsonl | codex-jsonl | opencode-json | opencode-sqlite | hermes-sqlite | hermes-jsonl
    path: str            # file or database
    session_id: str
    title: str
    updated: float       # epoch seconds of the last activity
    count: object        # approximate message count or None
    cwd: str
    extra: tuple = ()    # reader specific, e.g. OpenCode storage root

    @property
    def badge(self):
        return SOURCES[self.source]


@dataclass(frozen=True)
class Discovery:
    sessions: tuple
    looked: tuple        # (source label, path, state) — shown in the empty state and the footer
    other_projects: int  # matched sessions hidden because they belong to other folders
    unbound: int = 0     # sessions without a recorded folder (Hermes); listed only in all-projects mode
    errors: tuple = field(default=())


# ---------------------------------------------------------------------------------------------- roots

def roots(env=None):
    env = os.environ if env is None else env
    home = Path(env.get('HOME') or os.path.expanduser('~'))
    data = Path(env['XDG_DATA_HOME']) if env.get('XDG_DATA_HOME') else home / '.local' / 'share'
    return {
        'claude-code': Path(env['CLAUDE_CONFIG_DIR']) if env.get('CLAUDE_CONFIG_DIR') else home / '.claude',
        'codex': Path(env['CODEX_HOME']) if env.get('CODEX_HOME') else home / '.codex',
        'opencode': data / 'opencode',
        'hermes': Path(env['HERMES_HOME']) if env.get('HERMES_HOME') else home / '.hermes',
        'host': host_state_base(env, home),
    }


def host_state_base(env, home):
    ""
    if platform_compat.IS_WINDOWS:
        local = Path(env.get('LOCALAPPDATA') or Path(env.get('USERPROFILE') or home) / 'AppData' / 'Local')
        return local / 'host' / 'state'
    return Path(env['XDG_STATE_HOME']) if env.get('XDG_STATE_HOME') else home / '.local' / 'state'


def host_states(base):
    ""
    found = []
    try:
        for app in base.iterdir() if base.is_dir() else ():
            if not app.name.startswith('host') or app.is_symlink() or not (app / 'alpha').is_dir():
                continue
            for state in (app / 'alpha').iterdir():
                if state.is_dir() and not state.is_symlink() and not (state / '.moved-to-shared').exists():
                    found.append(state)
    except OSError:
        pass
    return sorted(found, key=_mtime, reverse=True)


def _real(path):
    try:
        return os.path.realpath(os.fspath(path))
    except (OSError, ValueError):
        return None


def _same_dir(a, b):
    if not a or not b or not isinstance(a, str):
        return False
    ra, rb = _real(a), _real(b)
    return ra is not None and ra == rb


# ---------------------------------------------------------------------------------------------- safe reads

def _open_regular(path, limit=-1):
    """Read-only descriptor of a regular, not-linked final component. Never creates or touches the file.
    limit: bytes, None for no limit, -1 for NATIVE_MAX_BYTES."""
    if limit == -1:
        limit = NATIVE_MAX_BYTES
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | platform_compat.O_NOFOLLOW | platform_compat.O_CLOEXEC | platform_compat.O_NONBLOCK)
    except OSError as exc:
        raise NativeImportError('Не удалось открыть файл только для чтения: ' + str(path)) from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise NativeImportError('Не обычный файл: ' + str(path))
    if limit is not None and info.st_size > limit:
        os.close(fd)
        raise NativeImportError('Файл сессии больше {} MiB: {}. Экспортируйте часть диалога и используйте /import ПУТЬ.'
                                .format(limit // (1024 * 1024), path))
    return fd, info


def _head_tail(path, head=HEAD_BYTES, tail=TAIL_BYTES):
    try:
        fd, info = _open_regular(path, None)
    except NativeImportError:
        return b'', b'', 0
    try:
        first = os.pread(fd, head, 0)
        if info.st_size <= head:
            first += b'\n'                 # whole file: its last line is complete
        last = os.pread(fd, tail, max(0, info.st_size - tail)) if info.st_size > head else b''
        return first, last, info.st_size
    finally:
        os.close(fd)


def _lines_of(chunk, *, tail=False):
    rows = chunk.split(b'\n')
    if tail and rows:
        rows = rows[1:]            # first piece of a tail is usually cut
    elif rows and not chunk.endswith(b'\n'):
        rows = rows[:-1]           # last piece of a head is usually cut
    for row in rows:
        row = row.strip()
        if row:
            try:
                value = json.loads(row)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                yield value


class _JsonlReader:
    """Iterates (record | None) per line; None marks an oversized or broken line. Read-only and bounded to the
    size the file had when it was opened: lines appended meanwhile (a session still running) are not read and
    `changed` tells the caller to say so."""

    def __init__(self, path):
        self.path = path
        self.changed = False

    def __iter__(self):
        fd, before = _open_regular(self.path)
        try:
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                count, remaining = 0, before.st_size
                while remaining > 0:
                    line = stream.readline(min(LINE_MAX + 1, remaining))
                    if not line:
                        break
                    remaining -= len(line)
                    count += 1
                    if count > MAX_RECORDS:
                        raise NativeImportError('Слишком много записей (>{}) в {}'.format(MAX_RECORDS, self.path))
                    if len(line) > LINE_MAX and not line.endswith(b'\n'):
                        while remaining > 0:              # skip the rest of an oversized record
                            rest = stream.readline(min(LINE_MAX, remaining))
                            if not rest:
                                break
                            remaining -= len(rest)
                            if rest.endswith(b'\n'):
                                break
                        yield None
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        value = json.loads(line)
                    except (ValueError, RecursionError):
                        yield None
                        continue
                    yield value if isinstance(value, dict) else None
            after = os.fstat(fd)
            self.changed = (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        finally:
            os.close(fd)


CHANGED_WARNING = 'Файл дописывался во время чтения (сессия ещё идёт?): прочитано состояние на момент открытия.'


def _connect_ro(path):
    """Read-only SQLite connection. Falls back to a private temporary copy when a WAL database cannot be
    opened read-only in place; the original files are only read either way."""
    uri = 'file:' + os.fspath(path).replace('?', '%3f').replace('#', '%23') + '?mode=ro'
    try:
        db = sqlite3.connect(uri, uri=True, timeout=1.0)
        db.execute('PRAGMA query_only = ON')
        db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
        return db, None
    except sqlite3.Error:
        pass
    folder = tempfile.mkdtemp(prefix='unicore-import-')
    os.chmod(folder, 0o700)
    try:
        for suffix in ('', '-wal'):
            source = os.fspath(path) + suffix
            if os.path.isfile(source) and not os.path.islink(source):
                shutil.copyfile(source, os.path.join(folder, 'copy.db' + suffix))
        db = sqlite3.connect('file:' + os.path.join(folder, 'copy.db') + '?mode=ro', uri=True, timeout=1.0)
        db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchall()
        return db, folder
    except (OSError, sqlite3.Error) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise NativeImportError('База не открывается только для чтения: ' + str(path)) from exc


class _ReadOnlyDB:
    def __init__(self, path):
        self.path = path
        self.db, self.copy = _connect_ro(path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()
        if self.copy:
            shutil.rmtree(self.copy, ignore_errors=True)

    def tables(self):
        return {row[0].lower(): row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}

    def columns(self, table):
        return [row[1] for row in self.db.execute('PRAGMA table_info("{}")'.format(table.replace('"', '""')))]


def _pick(columns, *names):
    lowered = {c.lower(): c for c in columns}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _q(name):
    return '"' + name.replace('"', '""') + '"'


# ---------------------------------------------------------------------------------------------- helpers

def _short(text, width=90):
    # Titles are shown in the picker: the same best-effort secret redaction as the archive itself.
    text = ' '.join(_sanitize(str(text or '')[:2000])[0].split())
    return text if len(text) <= width else text[:width - 1] + '…'


def _epoch(value):
    """ISO string, seconds or milliseconds → epoch seconds (0 when unknown)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str) and value:
        try:
            from datetime import datetime
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            try:
                return _epoch(float(value))
            except ValueError:
                return 0.0
    return 0.0


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _approx_count(path, keep):
    """Cheap message estimate from raw lines (no JSON parsing); None for big files."""
    try:
        fd, info = _open_regular(path, COUNT_MAX_BYTES)
    except NativeImportError:
        return None
    try:
        data = b''
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    return sum(1 for line in data.split(b'\n') if keep(line))


def _clip(text):
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT] + '\n[…сообщение обрезано при импорте]'


# ---------------------------------------------------------------------------------------------- Claude Code

_CLAUDE_LOCAL = re.compile(r'^\s*<(?:command-name|command-message|command-args|local-command-stdout|local-command-stderr|bash-input|bash-stdout|bash-stderr)>')


def claude_dir_name(project):
    return re.sub(r'[^A-Za-z0-9]', '-', os.fspath(project))


def _claude_user_text(content):
    """(text, tools, attachments, local) of a user message."""
    if isinstance(content, str):
        return ('', 0, 0, 1) if _CLAUDE_LOCAL.match(content) else (content, 0, 0, 0)
    texts, tools, attachments, local = [], 0, 0, 0
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get('type')
            if kind == 'text' and isinstance(block.get('text'), str):
                if _CLAUDE_LOCAL.match(block['text']):
                    local += 1
                else:
                    texts.append(block['text'])
            elif kind == 'tool_result':
                tools += 1
            elif kind in ('image', 'document'):
                attachments += 1
    return '\n'.join(texts), tools, attachments, local


def _claude_title_and_first(records):
    title, first = '', ''
    for record in records:
        kind = record.get('type')
        if kind == 'custom-title' and isinstance(record.get('customTitle'), str):
            title = record['customTitle']
        elif kind == 'summary' and isinstance(record.get('summary'), str) and not title:
            title = record['summary']
        elif (kind == 'user' and not first and not record.get('isSidechain') and not record.get('isMeta')
              and not record.get('isCompactSummary') and isinstance(record.get('message'), dict)):
            text = _claude_user_text(record['message'].get('content'))[0]
            if text.strip() and not text.lstrip().startswith('Caveat:'):
                first = text
    return title, first


def _claude_cwd(records):
    for record in records:
        if isinstance(record.get('cwd'), str) and record['cwd']:
            return record['cwd']
    return ''


def _claude_files(root, project, all_projects):
    base = root / 'projects'
    try:
        folders = [entry for entry in os.scandir(base) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []
    if not all_projects:
        wanted = {claude_dir_name(project), claude_dir_name(_real(project) or project)}
        # Long paths may be shortened by newer versions: also take folders sharing a long prefix.
        folders = [f for f in folders if f.name in wanted or any(len(w) > 180 and f.name.startswith(w[:180]) for w in wanted)]
    files = []
    for folder in folders:
        try:
            for entry in os.scandir(folder.path):
                if entry.name.endswith('.jsonl') and entry.is_file(follow_symlinks=False):
                    files.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
        except OSError:
            continue
    files.sort(reverse=True)
    return files[:SCAN_FILES]


_KIND = {name: re.compile(rb'"type"\s*:\s*"' + name.encode() + rb'"') for name in ('user', 'assistant', 'message')}
_ROLE = {name: re.compile(rb'"role"\s*:\s*"' + name.encode() + rb'"') for name in ('user', 'assistant')}
_FLAG = {name: re.compile(rb'"' + name.encode() + rb'"\s*:\s*true') for name in ('isSidechain', 'isMeta')}


def _claude_count_line(line):
    text = _KIND['assistant'].search(line) and re.search(rb'"type"\s*:\s*"text"', line)
    return ((_KIND['user'].search(line) or text) and b'"tool_result"' not in line
            and not _FLAG['isSidechain'].search(line) and not _FLAG['isMeta'].search(line) and b'"uuid"' in line)


def _discover_claude(root, project, all_projects, limit=LIST_LIMIT):
    found, other = [], 0
    for mtime, path in _claude_files(root, project, all_projects):
        if len(found) >= limit:
            break                        # files come newest first: the rest cannot reach the list
        head, tail, size = _head_tail(path)
        records = list(_lines_of(head)) + list(_lines_of(tail, tail=True))
        if not _claude_cwd(records) and size > HEAD_BYTES:
            head, tail, size = _head_tail(path, HEAD_RETRY)
            records = list(_lines_of(head)) + list(_lines_of(tail, tail=True))
        if not any(r.get('type') in ('user', 'assistant') for r in records):
            continue                    # summaries-only or empty file: nothing to import
        cwd = _claude_cwd(records)
        if not all_projects and not _same_dir(cwd, project):
            other += 1
            continue
        title, first = _claude_title_and_first(records)
        sid = Path(path).stem
        found.append(NativeSession('claude-code', 'claude-code:' + path, 'claude-jsonl', path, sid,
                                   _short(title or first or sid), mtime, None, cwd))
    return found, other


def read_claude(path):
    """Active branch of a Claude Code session JSONL → (records, attachments, warnings)."""
    nodes, order, titles = {}, [], []
    bad = sidechain = meta = 0
    seen_message = False
    reader = _JsonlReader(path)
    for index, record in enumerate(reader):
        if record is None:
            bad += 1
            continue
        kind = record.get('type')
        if kind in ('summary', 'custom-title'):
            titles.append(record)
            continue
        uid = record.get('uuid')
        if not isinstance(uid, str) or not uid:
            meta += 1                    # file-history snapshots, queue operations, unknown records
            continue
        if kind in ('user', 'assistant'):
            seen_message = True
        parent = record.get('parentUuid')
        nodes[uid] = {'type': kind, 'parent': parent if isinstance(parent, str) else None,
                      'logical': record.get('logicalParentUuid') if isinstance(record.get('logicalParentUuid'), str) else None,
                      'subtype': record.get('subtype'), 'side': record.get('isSidechain') is True,
                      'meta': record.get('isMeta') is True, 'compact': record.get('isCompactSummary') is True,
                      'message': record.get('message') if kind in ('user', 'assistant') else None,
                      'time': str(record.get('timestamp') or ''), 'index': index}
        if record.get('isSidechain') is True:
            sidechain += 1
        order.append(uid)
    if not seen_message:
        raise NativeImportError('Формат Claude Code не распознан (нет записей user/assistant с uuid): ' + str(path))
    children = set()
    for node in nodes.values():
        if not node['side'] and node['parent']:
            children.add(node['parent'])
        if not node['side'] and node['parent'] is None and node['logical']:
            children.add(node['logical'])       # compact boundary continues this record
    leaves = [uid for uid in order if uid not in children and not nodes[uid]['side'] and not nodes[uid]['meta']
              and nodes[uid]['type'] in ('user', 'assistant')]
    if not leaves:
        raise NativeImportError('В сессии Claude Code нет основной ветки (только sidechain): ' + str(path))
    leaf = max(leaves, key=lambda uid: (nodes[uid]['time'], nodes[uid]['index']))
    chain, seen, broken, crossed = [], set(), False, 0
    current = leaf
    while current is not None:
        if current in seen:
            broken = True
            break
        seen.add(current)
        node = nodes.get(current)
        if node is None:
            broken = True
            break
        chain.append(node)
        nxt = node['parent']
        if nxt is None and node['type'] == 'system' and node['subtype'] == 'compact_boundary' and node['logical']:
            nxt, crossed = node['logical'], crossed + 1
        current = nxt
    chain.reverse()
    messages, attachments = [], 0
    tools = thinking = local = skipped_meta = notes = 0
    last_assistant_id = None
    for node in chain:
        if node['type'] not in ('user', 'assistant') or node['side']:
            skipped_meta += 1
            last_assistant_id = None
            continue
        message = node['message'] if isinstance(node['message'], dict) else {}
        if node['meta']:
            skipped_meta += 1
            continue
        if node['type'] == 'user':
            text, t, a, l = _claude_user_text(message.get('content'))
            tools += t; attachments += a; local += l
            last_assistant_id = None
            if node['compact']:
                if text.strip():
                    messages.append(('compaction_summary', _clip(text)))
                    notes += 1
                continue
            if text.strip():
                messages.append(('user', _clip(text)))
            continue
        content = message.get('content')
        texts = []
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'text' and isinstance(block.get('text'), str):
                    texts.append(block['text'])
                elif block.get('type') in ('thinking', 'redacted_thinking'):
                    thinking += 1
                elif block.get('type') in ('tool_use', 'server_tool_use'):
                    tools += 1
        text = '\n'.join(texts)
        mid = message.get('id')
        if not text.strip():
            last_assistant_id = mid or last_assistant_id
            continue
        if messages and messages[-1][0] == 'assistant' and mid and mid == last_assistant_id:
            messages[-1] = ('assistant', _clip(messages[-1][1] + '\n' + text))   # one API reply split in records
        else:
            messages.append(('assistant', _clip(text)))
        last_assistant_id = mid
    warnings = ['Claude Code JSONL ветвится: восстановлена активная ветка — цепочка parentUuid от последней записи '
                'вне sidechain. Записей в файле: {}, в ветке: {}.'.format(len(nodes), len(chain))]
    if len(leaves) > 1:
        warnings.append('Найдено веток: {}; прочие (откаты, правки) пропущены.'.format(len(leaves)))
    if sidechain:
        warnings.append('Пропущено записей sidechain (подагенты): {}.'.format(sidechain))
    omitted = []
    if tools:
        omitted.append('вызовы инструментов и их результаты: {}'.format(tools))
    if thinking:
        omitted.append('блоки размышлений: {}'.format(thinking))
    if local:
        omitted.append('локальные команды: {}'.format(local))
    if skipped_meta or meta:
        omitted.append('служебные/системные записи: {}'.format(skipped_meta + meta))
    if omitted:
        warnings.append('Пропущено — ' + '; '.join(omitted) + '.')
    if notes:
        warnings.append('Сводки сжатия (compaction) включены как отмеченные заметки archived_role=compaction_summary.')
    if crossed:
        warnings.append('История продолжена через границу сжатия (logicalParentUuid): {}.'.format(crossed))
    if broken:
        warnings.append('Цепочка parentUuid прервана: начало истории не найдено в файле.')
    if bad:
        warnings.append('Нечитаемых или слишком больших записей пропущено: {}.'.format(bad))
    if reader.changed:
        warnings.append(CHANGED_WARNING)
    return messages, attachments, warnings


# ---------------------------------------------------------------------------------------------- Codex

_CODEX_CONTEXT = re.compile(r'^\s*(?:<environment_context>|<user_instructions>|<INSTRUCTIONS>|# AGENTS\.md instructions|<turn_aborted>|<user_shell_command>)')


def _codex_files(root):
    base = root / 'sessions'
    files = []
    try:
        years = sorted((e for e in os.scandir(base) if e.is_dir(follow_symlinks=False)), key=lambda e: e.name, reverse=True)
    except OSError:
        return []
    for year in years:
        for month in sorted((e for e in os.scandir(year.path) if e.is_dir(follow_symlinks=False)), key=lambda e: e.name, reverse=True):
            for day in sorted((e for e in os.scandir(month.path) if e.is_dir(follow_symlinks=False)), key=lambda e: e.name, reverse=True):
                for entry in os.scandir(day.path):
                    if entry.name.startswith('rollout-') and entry.name.endswith('.jsonl') and entry.is_file(follow_symlinks=False):
                        files.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
                if len(files) >= SCAN_FILES:
                    files.sort(reverse=True)
                    return files
    files.sort(reverse=True)
    return files


def _codex_item(record, legacy):
    """The response item inside a rollout line, or None."""
    if legacy:
        return record if isinstance(record.get('type'), str) and 'record_type' not in record else None
    if record.get('type') == 'response_item' and isinstance(record.get('payload'), dict):
        return record['payload']
    return None


def _codex_texts(content, kinds):
    texts, attachments = [], 0
    if isinstance(content, str):
        return content, 0
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict):
            if block.get('type') in kinds and isinstance(block.get('text'), str):
                texts.append(block['text'])
            elif block.get('type') in ('input_image', 'image', 'local_image'):
                attachments += 1
    return '\n'.join(texts), attachments


def _codex_meta(records):
    """(format, id, cwd, version) from the first lines, or None when the shape is unknown."""
    if not records:
        return None
    first = records[0]
    if first.get('type') == 'session_meta' and isinstance(first.get('payload'), dict):
        payload = first['payload']
        return ('rollout', str(payload.get('id') or ''), payload.get('cwd') if isinstance(payload.get('cwd'), str) else '',
                str(payload.get('cli_version') or ''))
    if isinstance(first.get('id'), str) and 'timestamp' in first and 'type' not in first:
        cwd = ''
        for record in records[1:]:
            if record.get('type') == 'message':
                text = _codex_texts(record.get('content'), ('input_text',))[0]
                match = re.search(r'<cwd>([^<]+)</cwd>', text)
                if match:
                    cwd = match.group(1).strip()
                    break
        return ('legacy', first['id'], cwd, '')
    return None


def _codex_first_user(records, legacy):
    for record in records:
        item = _codex_item(record, legacy)
        if item and item.get('type') == 'message' and item.get('role') == 'user':
            text = _codex_texts(item.get('content'), ('input_text',))[0]
            if text.strip() and not _CODEX_CONTEXT.match(text):
                return text
        if not legacy and record.get('type') == 'event_msg' and isinstance(record.get('payload'), dict) \
                and record['payload'].get('type') == 'user_message' and isinstance(record['payload'].get('message'), str):
            if record['payload']['message'].strip() and not _CODEX_CONTEXT.match(record['payload']['message']):
                return record['payload']['message']
    return ''


def _codex_count_line(line):
    return (_KIND['message'].search(line) and (_ROLE['user'].search(line) or _ROLE['assistant'].search(line))
            and b'<environment_context>' not in line and b'<user_instructions>' not in line
            and b'AGENTS.md instructions' not in line)


def _discover_codex(root, project, all_projects, limit=LIST_LIMIT):
    found, other = [], 0
    for mtime, path in _codex_files(root):
        if len(found) >= limit:
            break
        head, _, size = _head_tail(path, HEAD_BYTES, 0)
        records = list(_lines_of(head))
        if not records and size > HEAD_BYTES:
            head, _, _ = _head_tail(path, HEAD_RETRY, 0)
            records = list(_lines_of(head))
        meta = _codex_meta(records)
        if meta is None:
            continue
        _, sid, cwd, _ = meta
        if not all_projects and not _same_dir(cwd, project):
            other += 1
            continue
        first = _codex_first_user(records, meta[0] == 'legacy')
        if not first and size > len(head):
            first = _codex_first_user(list(_lines_of(_head_tail(path, HEAD_RETRY, 0)[0])), meta[0] == 'legacy')
        found.append(NativeSession('codex', 'codex:' + path, 'codex-jsonl', path, sid or Path(path).stem,
                                   _short(first or Path(path).stem), mtime, None, cwd))
    return found, other


def read_codex(path):
    reader = _JsonlReader(path)
    records = iter(reader)
    first = next(records, None)
    if first is None:
        raise NativeImportError('Формат Codex не распознан (пустая или нечитаемая первая строка): ' + str(path))
    meta = _codex_meta([first])
    if meta is None:
        raise NativeImportError('Формат Codex не распознан (нет session_meta): ' + str(path))
    legacy = meta[0] == 'legacy'
    messages, attachments = [], 0
    reasoning = tools = context = events = other = bad = notes = 0
    for record in records:
        if record is None:
            bad += 1
            continue
        if not legacy and record.get('type') == 'compacted' and isinstance(record.get('payload'), dict):
            text = record['payload'].get('message')
            if isinstance(text, str) and text.strip():
                messages.append(('compaction_summary', _clip(text)))
                notes += 1
            continue
        item = _codex_item(record, legacy)
        if item is None:
            if not legacy and record.get('type') in ('event_msg', 'turn_context', 'session_meta'):
                events += 1
            else:
                other += 1
            continue
        kind = item.get('type')
        if kind == 'message':
            role = item.get('role')
            if role == 'user':
                text, n = _codex_texts(item.get('content'), ('input_text', 'text'))
                attachments += n
                if _CODEX_CONTEXT.match(text):
                    context += 1
                elif text.strip():
                    messages.append(('user', _clip(text)))
            elif role == 'assistant':
                text, _ = _codex_texts(item.get('content'), ('output_text', 'text'))
                if text.strip():
                    messages.append(('assistant', _clip(text)))
            else:
                context += 1                # developer/system instructions
        elif kind == 'reasoning':
            reasoning += 1
        elif kind in ('function_call', 'function_call_output', 'custom_tool_call', 'custom_tool_call_output',
                      'local_shell_call', 'web_search_call', 'tool_search_call', 'mcp_tool_call'):
            tools += 1
        else:
            other += 1
    if not messages:
        raise NativeImportError('В файле Codex нет сообщений пользователя или ассистента: ' + str(path))
    warnings = ['Codex rollout ({}{}): импортированы только сообщения user/assistant.'.format(
        'устаревший формат' if legacy else 'session_meta', ', cli ' + meta[3] if meta[3] else '')]
    omitted = []
    if reasoning:
        omitted.append('рассуждения: {}'.format(reasoning))
    if tools:
        omitted.append('вызовы функций и их вывод: {}'.format(tools))
    if context:
        omitted.append('окружение/инструкции: {}'.format(context))
    if events or other:
        omitted.append('служебные события: {}'.format(events + other))
    if omitted:
        warnings.append('Пропущено — ' + '; '.join(omitted) + '.')
    if notes:
        warnings.append('Сводки сжатия включены как заметки archived_role=compaction_summary.')
    if bad:
        warnings.append('Нечитаемых или слишком больших записей пропущено: {}.'.format(bad))
    if reader.changed:
        warnings.append(CHANGED_WARNING)
    return messages, attachments, warnings


# ---------------------------------------------------------------------------------------------- OpenCode

def _json_file(path, limit=4 * 1024 * 1024):
    try:
        fd, _ = _open_regular(path, limit)
    except NativeImportError:
        return None
    try:
        data = b''
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    try:
        value = json.loads(data.decode('utf-8', 'replace'))
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _opencode_layout(storage):
    """(session json files, message dir for a session id, part dir for (session id, message id))."""
    sessions = []
    base = storage / 'session'
    try:
        groups = [e for e in os.scandir(base) if e.is_dir(follow_symlinks=False)]
    except OSError:
        groups = []
    nested = (base / 'info').is_dir()
    for group in groups:
        if nested and group.name in ('message', 'part'):
            continue
        try:
            for entry in os.scandir(group.path):
                if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False):
                    sessions.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
        except OSError:
            continue
    sessions.sort(reverse=True)

    def message_dir(sid):
        for candidate in (storage / 'message' / sid, base / 'message' / sid):
            if candidate.is_dir():
                return candidate
        return None

    def part_dir(sid, mid):
        for candidate in (storage / 'part' / mid, base / 'part' / sid / mid):
            if candidate.is_dir():
                return candidate
        return None
    return sessions[:SCAN_FILES], message_dir, part_dir


def _opencode_dbs(root):
    try:
        return sorted(e.path for e in os.scandir(root) if e.name.endswith(('.db', '.sqlite', '.sqlite3'))
                      and e.is_file(follow_symlinks=False))
    except OSError:
        return []


def _discover_opencode(root, project, all_projects):
    found, other, looked = [], 0, []
    storage = root / 'storage'
    if (storage / 'session').is_dir():
        looked.append(str(storage))
        files, message_dir, _ = _opencode_layout(storage)
        for mtime, path in files:
            info = _json_file(path, 1024 * 1024)
            if not info or not isinstance(info.get('id'), str):
                continue
            if info.get('parentID'):
                continue                 # child task sessions
            cwd = info.get('directory') if isinstance(info.get('directory'), str) else ''
            if not all_projects and not _same_dir(cwd, project):
                other += 1
                continue
            times = info.get('time') if isinstance(info.get('time'), dict) else {}
            updated = _epoch(times.get('updated')) or _epoch(times.get('created')) or mtime
            folder = message_dir(info['id'])
            try:
                count = len([n for n in os.listdir(folder) if n.endswith('.json')]) if folder else 0
            except OSError:
                count = None
            if count == 0:
                continue                 # an empty session: nothing to import
            found.append(NativeSession('opencode', 'opencode:' + info['id'], 'opencode-json', path, info['id'],
                                       _short(info.get('title') or info['id']), updated, count, cwd, (str(storage),)))
    for database in _opencode_dbs(root):
        looked.append(database)
        try:
            rows = _opencode_db_sessions(database)
        except (NativeImportError, sqlite3.Error):
            continue                     # unrelated or unknown database next to the storage: not an error
        for row in rows:
            if not all_projects and not _same_dir(row.cwd, project):
                other += 1
                continue
            found.append(row)
    return found, other, looked


def read_opencode_json(session):
    storage = Path(session.extra[0])
    info = _json_file(session.path, 1024 * 1024)
    if not info or info.get('id') != session.session_id:
        raise NativeImportError('Формат сессии OpenCode не распознан: ' + session.path)
    _, message_dir, part_dir = _opencode_layout(storage)
    folder = message_dir(session.session_id)
    if folder is None:
        raise NativeImportError('Сообщения сессии OpenCode не найдены рядом с ' + session.path)
    rows = []
    for name in sorted(os.listdir(folder)):
        if name.endswith('.json'):
            value = _json_file(folder / name)
            if value and isinstance(value.get('id'), str):
                times = value.get('time') if isinstance(value.get('time'), dict) else {}
                rows.append((_epoch(times.get('created')), value['id'], value))
        if len(rows) > MAX_RECORDS:
            raise NativeImportError('Слишком много сообщений OpenCode: ' + str(folder))
    rows.sort(key=lambda r: (r[0], r[1]))
    messages, attachments = [], 0
    counts = {'reasoning': 0, 'tool': 0, 'synthetic': 0, 'other': 0}
    notes = 0
    for _, mid, value in rows:
        role = value.get('role')
        parts_folder = part_dir(session.session_id, mid)
        parts = []
        if parts_folder is not None:
            for name in sorted(os.listdir(parts_folder)):
                if name.endswith('.json'):
                    part = _json_file(parts_folder / name)
                    if part:
                        parts.append(part)
        elif isinstance(value.get('parts'), list):
            parts = [p for p in value['parts'] if isinstance(p, dict)]
        text, n = _opencode_parts(parts, counts)
        attachments += n
        if not text.strip():
            continue
        if role == 'assistant' and value.get('summary') is True:
            messages.append(('compaction_summary', _clip(text)))
            notes += 1
        elif role in ('user', 'assistant'):
            messages.append((role, _clip(text)))
        else:
            counts['other'] += 1
    return messages, attachments, _opencode_warnings('JSON storage', counts, notes)


def _opencode_parts(parts, counts):
    texts, attachments = [], 0
    for part in parts:
        kind = part.get('type')
        if kind == 'text' and isinstance(part.get('text'), str):
            if part.get('synthetic') is True:
                counts['synthetic'] += 1
            else:
                texts.append(part['text'])
        elif kind == 'reasoning':
            counts['reasoning'] += 1
        elif kind == 'tool':
            counts['tool'] += 1
        elif kind == 'file':
            attachments += 1
        else:
            counts['other'] += 1
    return '\n'.join(texts), attachments


def _opencode_warnings(layout, counts, notes):
    warnings = ['OpenCode ({}): импортированы только текстовые части сообщений user/assistant.'.format(layout)]
    omitted = []
    if counts['tool']:
        omitted.append('инструменты: {}'.format(counts['tool']))
    if counts['reasoning']:
        omitted.append('рассуждения: {}'.format(counts['reasoning']))
    if counts['synthetic']:
        omitted.append('синтетические вставки: {}'.format(counts['synthetic']))
    if counts['other']:
        omitted.append('служебные части: {}'.format(counts['other']))
    if omitted:
        warnings.append('Пропущено — ' + '; '.join(omitted) + '.')
    if notes:
        warnings.append('Сводки сжатия включены как заметки archived_role=compaction_summary.')
    return warnings


def _row_get(row, columns, data, *names):
    for name in names:
        column = _pick(columns, name)
        if column is not None and row.get(column) is not None:
            return row[column]
    for name in names:
        if isinstance(data, dict) and data.get(name) is not None:
            return data[name]
    return None


def _row_data(row, columns):
    column = _pick(columns, 'data', 'json', 'info')
    if column is None or not isinstance(row.get(column), str):
        return {}
    try:
        value = json.loads(row[column])
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _opencode_db_schema(db):
    tables = db.tables()
    session = tables.get('session') or tables.get('sessions')
    message = tables.get('message') or tables.get('messages')
    if not session or not message:
        raise NativeImportError('База OpenCode без таблиц session/message: ' + str(db.path) + ' (таблицы: '
                                + ', '.join(sorted(tables)[:12]) + ')')
    return session, message, tables.get('part') or tables.get('parts'), tables.get('project') or tables.get('projects')


def _opencode_db_sessions(database):
    result = []
    with _ReadOnlyDB(database) as db:
        session, _, _, project = _opencode_db_schema(db)
        columns = db.columns(session)
        worktrees = {}
        if project:
            pcols = db.columns(project)
            for raw in db.db.execute('SELECT * FROM ' + _q(project) + ' LIMIT 10000'):
                row = dict(zip(pcols, raw)); data = _row_data(row, pcols)
                pid = _row_get(row, pcols, data, 'id')
                tree = _row_get(row, pcols, data, 'worktree', 'directory', 'path')
                if pid is not None and isinstance(tree, str):
                    worktrees[pid] = tree
        for raw in db.db.execute('SELECT * FROM ' + _q(session) + ' LIMIT 20000'):
            row = dict(zip(columns, raw)); data = _row_data(row, columns)
            sid = _row_get(row, columns, data, 'id')
            if not isinstance(sid, str):
                continue
            if _row_get(row, columns, data, 'parent_id', 'parentID', 'parentId'):
                continue
            cwd = _row_get(row, columns, data, 'directory', 'cwd', 'worktree')
            if not isinstance(cwd, str):
                cwd = worktrees.get(_row_get(row, columns, data, 'project_id', 'projectID'), '')
            times = data.get('time') if isinstance(data.get('time'), dict) else {}
            updated = _epoch(_row_get(row, columns, data, 'time_updated', 'updated_at', 'updated', 'time_created', 'created_at')
                             or times.get('updated') or times.get('created'))
            title = _row_get(row, columns, data, 'title') or sid
            result.append(NativeSession('opencode', 'opencode-db:' + database + ':' + sid, 'opencode-sqlite', database, sid,
                                        _short(title), updated, None, cwd))
    return result


def read_opencode_db(session):
    with _ReadOnlyDB(session.path) as db:
        _, message, part, _ = _opencode_db_schema(db)
        mcols = db.columns(message)
        sid_col = _pick(mcols, 'session_id', 'sessionID', 'sessionId')
        if sid_col is None:
            raise NativeImportError('Таблица сообщений OpenCode не распознана: ' + session.path)
        rows = []
        for raw in db.db.execute('SELECT * FROM {} WHERE {} = ? LIMIT {}'.format(_q(message), _q(sid_col), MAX_RECORDS),
                                 (session.session_id,)):
            row = dict(zip(mcols, raw)); data = _row_data(row, mcols)
            times = data.get('time') if isinstance(data.get('time'), dict) else {}
            created = _epoch(_row_get(row, mcols, data, 'time_created', 'created_at') or times.get('created'))
            rows.append((created, str(_row_get(row, mcols, data, 'id') or ''), row, data))
        rows.sort(key=lambda r: (r[0], r[1]))
        pcols = db.columns(part) if part else []
        pmid = _pick(pcols, 'message_id', 'messageID', 'messageId') if part else None
        messages, attachments, notes = [], 0, 0
        counts = {'reasoning': 0, 'tool': 0, 'synthetic': 0, 'other': 0}
        for _, mid, row, data in rows:
            parts = []
            if pmid is not None:
                for raw in db.db.execute('SELECT * FROM {} WHERE {} = ? LIMIT 10000'.format(_q(part), _q(pmid)), (mid,)):
                    prow = dict(zip(pcols, raw)); pdata = _row_data(prow, pcols)
                    merged = dict(pdata)
                    for key in ('type', 'text', 'synthetic', 'id'):
                        value = _row_get(prow, pcols, pdata, key)
                        if value is not None:
                            merged[key] = value
                    parts.append(merged)
                parts.sort(key=lambda p: str(p.get('id') or ''))
            elif isinstance(data.get('parts'), list):
                parts = [p for p in data['parts'] if isinstance(p, dict)]
            text, n = _opencode_parts(parts, counts)
            attachments += n
            role = _row_get(row, mcols, data, 'role')
            if not text.strip():
                continue
            if role == 'assistant' and data.get('summary') is True:
                messages.append(('compaction_summary', _clip(text))); notes += 1
            elif role in ('user', 'assistant'):
                messages.append((role, _clip(text)))
            else:
                counts['other'] += 1
    if not rows:
        raise NativeImportError('Сообщения сессии OpenCode не найдены в базе: ' + session.path)
    return messages, attachments, _opencode_warnings('SQLite, схема определена по столбцам', counts, notes)


# ---------------------------------------------------------------------------------------------- Hermes

_HERMES_DIR_COLUMNS = ('cwd', 'working_dir', 'working_directory', 'workdir', 'directory', 'project_dir', 'project_path', 'project')


def _hermes_session_cwd(row, columns):
    column = _pick(columns, *_HERMES_DIR_COLUMNS)
    if column is not None and isinstance(row.get(column), str):
        return row[column]
    for name in ('model_config', 'metadata', 'meta', 'extra'):
        column = _pick(columns, name)
        if column is not None and isinstance(row.get(column), str) and row[column].startswith('{'):
            try:
                value = json.loads(row[column])
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                for key in _HERMES_DIR_COLUMNS:
                    if isinstance(value.get(key), str):
                        return value[key]
    return ''


def _hermes_db_sessions(database):
    result = []
    with _ReadOnlyDB(database) as db:
        tables = db.tables()
        if 'sessions' not in tables or 'messages' not in tables:
            raise NativeImportError('База Hermes без таблиц sessions/messages: ' + database)
        scols, mcols = db.columns(tables['sessions']), db.columns(tables['messages'])
        sid_col = _pick(mcols, 'session_id')
        if _pick(scols, 'id') is None or sid_col is None or _pick(mcols, 'role') is None:
            raise NativeImportError('Схема Hermes state.db не распознана: ' + database)
        time_col = _pick(mcols, 'timestamp', 'created_at', 'ts')
        stats = {}
        query = "SELECT {}, SUM({} IN ('user', 'assistant')), {} FROM {} GROUP BY {}".format(
            _q(sid_col), _q(_pick(mcols, 'role')), ('MAX(' + _q(time_col) + ')') if time_col else 'NULL',
            _q(tables['messages']), _q(sid_col))
        for sid, count, last in db.db.execute(query):
            stats[sid] = (count, last)
        first_user = {}
        content_col = _pick(mcols, 'content')
        id_col = _pick(mcols, 'id')
        if content_col:
            # First person message per session, for the title when the session has none.
            query = 'SELECT {s}, substr({c}, 1, 300) FROM {t} WHERE {r} = ? ORDER BY {o}'.format(
                s=_q(sid_col), c=_q(content_col), t=_q(tables['messages']), r=_q(_pick(mcols, 'role')),
                o=_q(id_col) if id_col else 'rowid')
            for sid, text in db.db.execute(query, ('user',)):
                if sid not in first_user and isinstance(text, str) and text.strip():
                    first_user[sid] = text
        for raw in db.db.execute('SELECT * FROM {} LIMIT 20000'.format(_q(tables['sessions']))):
            row = dict(zip(scols, raw))
            sid = row.get(_pick(scols, 'id'))
            if not isinstance(sid, str) or sid not in stats:
                continue
            parent = _pick(scols, 'parent_session_id', 'parent_id')
            if parent and row.get(parent):
                continue
            count, last = stats[sid]
            updated = _epoch(last) or _epoch(row.get(_pick(scols, 'ended_at', 'updated_at') or '')) \
                or _epoch(row.get(_pick(scols, 'started_at', 'created_at') or ''))
            title = row.get(_pick(scols, 'title') or '') or first_user.get(sid) or sid
            result.append(NativeSession('hermes', 'hermes-db:' + sid, 'hermes-sqlite', database, sid, _short(title),
                                        updated, count, _hermes_session_cwd(row, scols)))
    return result


def _hermes_content(content, counts):
    if isinstance(content, str) and content.lstrip().startswith('['):
        try:
            parsed = json.loads(content)
            if isinstance(parsed, list):
                content = parsed
        except (ValueError, RecursionError):
            pass
    if isinstance(content, str):
        return content, 0
    texts, attachments = [], 0
    for part in content if isinstance(content, list) else ():
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
            texts.append(part['text'])
        elif isinstance(part, dict) and part.get('type') in ('image_url', 'image', 'input_audio', 'file', 'document'):
            attachments += 1
        else:
            counts['other'] += 1
    return '\n'.join(texts), attachments


def _hermes_rows(rows, counts):
    messages, attachments = [], 0
    for row in rows:
        if 'active' in row and row['active'] in (0, False):
            counts['inactive'] += 1; continue
        if row.get('compacted') in (1, True):
            counts['inactive'] += 1; continue
        role = row.get('role')
        text, n = _hermes_content(row.get('content'), counts)
        attachments += n
        if row.get('reasoning'):
            counts['reasoning'] += 1
        if role == 'tool':
            counts['tool'] += 1; continue
        if row.get('tool_calls') not in (None, '', '[]', []):
            counts['tool'] += 1
        if role in ('system', 'developer'):
            counts['system'] += 1; continue
        if role not in ('user', 'assistant'):
            counts['other'] += 1; continue
        if text.strip():
            messages.append((role, _clip(text)))
    return messages, attachments


def _hermes_warnings(layout, counts):
    warnings = ['Hermes ({}): импортированы только сообщения user/assistant; system prompt и настройки не переносятся.'.format(layout)]
    omitted = []
    for key, label in (('tool', 'вызовы инструментов и результаты'), ('reasoning', 'рассуждения'),
                       ('system', 'системные сообщения'), ('inactive', 'отменённые/сжатые строки'), ('other', 'прочее')):
        if counts[key]:
            omitted.append('{}: {}'.format(label, counts[key]))
    if omitted:
        warnings.append('Пропущено — ' + '; '.join(omitted) + '.')
    return warnings


def _hermes_counts():
    return {'tool': 0, 'reasoning': 0, 'system': 0, 'inactive': 0, 'other': 0}


def read_hermes_db(session):
    with _ReadOnlyDB(session.path) as db:
        tables = db.tables()
        if 'messages' not in tables:
            raise NativeImportError('База Hermes без таблицы messages: ' + session.path)
        mcols = db.columns(tables['messages'])
        sid_col = _pick(mcols, 'session_id')
        if sid_col is None or _pick(mcols, 'role') is None:
            raise NativeImportError('Схема Hermes state.db не распознана: ' + session.path)
        order = _pick(mcols, 'id') or 'rowid'
        rows = [dict(zip(mcols, raw)) for raw in db.db.execute(
            'SELECT * FROM {} WHERE {} = ? ORDER BY {} LIMIT {}'.format(_q(tables['messages']), _q(sid_col), _q(order) if order != 'rowid' else order, MAX_RECORDS),
            (session.session_id,))]
    normal = [{k.lower(): v for k, v in row.items()} for row in rows]
    counts = _hermes_counts()
    messages, attachments = _hermes_rows(normal, counts)
    if not rows:
        raise NativeImportError('Сообщения сессии Hermes не найдены: ' + session.path)
    return messages, attachments, _hermes_warnings('state.db, схема определена по столбцам', counts)


def _hermes_jsonl_shape(records):
    """('object', session) | ('lines', meta) | None."""
    if len(records) == 1 and isinstance(records[0].get('messages'), list):
        return 'object', records[0]
    if records and any(isinstance(r.get('role'), str) for r in records):
        meta = next((r for r in records if not isinstance(r.get('role'), str) or r.get('role') == 'session_meta'), {})
        return 'lines', meta
    return None


def _cwd_of(value):
    for key in _HERMES_DIR_COLUMNS:
        if isinstance(value.get(key), str):
            return value[key]
    return ''


def _discover_hermes_jsonl(root):
    result = []
    folder = root / 'sessions'
    try:
        files = sorted(((e.stat(follow_symlinks=False).st_mtime, e.path) for e in os.scandir(folder)
                        if e.name.endswith('.jsonl') and e.is_file(follow_symlinks=False)), reverse=True)[:SCAN_FILES]
    except OSError:
        return result
    for mtime, path in files:
        head, _, size = _head_tail(path, HEAD_BYTES, 0)
        records = list(_lines_of(head))
        shape = _hermes_jsonl_shape(records)
        if shape is None:
            continue
        kind, value = shape
        if kind == 'object':
            sid = value.get('id') if isinstance(value.get('id'), str) else Path(path).stem
            first = next((m.get('content') for m in value['messages'] if isinstance(m, dict) and m.get('role') == 'user'
                          and isinstance(m.get('content'), str)), '')
            count = len(value['messages'])
        else:
            sid = value.get('session_id') or value.get('id') or Path(path).stem
            first = next((r.get('content') for r in records if r.get('role') == 'user' and isinstance(r.get('content'), str)), '')
            count = None
        title = value.get('title') if isinstance(value.get('title'), str) else first
        result.append(NativeSession('hermes', 'hermes-jsonl:' + path, 'hermes-jsonl', path, str(sid), _short(title or sid),
                                    mtime, count, _cwd_of(value)))
    return result


def read_hermes_jsonl(path):
    records = [r for r in _JsonlReader(path) if r is not None]
    shape = _hermes_jsonl_shape(records)
    if shape is None:
        raise NativeImportError('Формат Hermes JSONL не распознан: ' + str(path))
    counts = _hermes_counts()
    if shape[0] == 'object':
        rows = [m for m in shape[1]['messages'] if isinstance(m, dict)]
    else:
        rows = [r for r in records if isinstance(r.get('role'), str) and r.get('role') != 'session_meta']
    messages, attachments = _hermes_rows(rows, counts)
    return messages, attachments, _hermes_warnings('JSONL', counts)


def _discover_hermes(root, project, all_projects):
    found, looked, unbound, other, errors = [], [], 0, 0, []
    database = root / 'state.db'
    rows = []
    if database.is_file():
        looked.append(str(database))
        try:
            rows.extend(_hermes_db_sessions(str(database)))
        except (NativeImportError, sqlite3.Error) as exc:
            errors.append('Hermes state.db: ' + (str(exc) if isinstance(exc, NativeImportError) else
                          'база не читается (' + type(exc).__name__ + '): ' + str(database)))
    if (root / 'sessions').is_dir():
        looked.append(str(root / 'sessions'))
        known = {r.session_id for r in rows}
        rows.extend(r for r in _discover_hermes_jsonl(root) if r.session_id not in known)
    for row in rows:
        if not row.cwd:
            unbound += 1
            if all_projects:
                found.append(row)
        elif all_projects or _same_dir(row.cwd, project):
            found.append(row)
        else:
            other += 1
    return found, other, unbound, looked, errors


# ---------------------------------------------------------------------------------------------- public API

def discover(project, *, all_projects=False, limit=LIST_LIMIT, env=None):
    """Newest sessions of the four tools for this folder (or for all folders). Read-only; never raises for
    a broken store: the problem is reported in `errors` and the other sources still list."""
    places = roots(env)
    sessions, looked, errors = [], [], []
    other = unbound = 0
    for source, finder in (('claude-code', _discover_claude), ('codex', _discover_codex)):
        root = places[source]
        where = root / ('projects' if source == 'claude-code' else 'sessions')
        try:
            rows, hidden = finder(root, project, all_projects, limit)
        except (OSError, ValueError, sqlite3.Error) as exc:
            rows, hidden = [], 0
            errors.append(SOURCES[source] + ': ' + str(exc)[:200])
        looked.append((SOURCES[source], str(where), 'найдено ' + str(len(rows)) if where.is_dir() else 'нет папки'))
        sessions.extend(rows); other += hidden
    try:
        rows, hidden, places_seen = _discover_opencode(places['opencode'], project, all_projects)
    except (OSError, ValueError, sqlite3.Error) as exc:
        rows, hidden, places_seen = [], 0, []
        errors.append('OpenCode: ' + str(exc)[:200])
    looked.append(('OpenCode', ', '.join(places_seen) or str(places['opencode']),
                   'найдено ' + str(len(rows)) if places_seen else 'нет хранилища'))
    sessions.extend(rows); other += hidden
    try:
        rows, hidden, unbound, places_seen, problems = _discover_hermes(places['hermes'], project, all_projects)
        errors.extend(problems)
    except (OSError, ValueError, sqlite3.Error) as exc:
        rows, hidden, places_seen = [], 0, []
        errors.append('Hermes: ' + str(exc)[:200])
    looked.append(('Hermes', ', '.join(places_seen) or str(places['hermes']),
                   'найдено ' + str(len(rows)) if places_seen else 'нет state.db и sessions/'))
    sessions.extend(rows); other += hidden
    try:
        rows, hidden, places_seen = _discover_host(places['host'], project, all_projects)
    except (OSError, ValueError, sqlite3.Error) as exc:
        rows, hidden, places_seen = [], 0, []
        errors.append('HOST: ' + str(exc)[:200])
    looked.append((SOURCES['host'], ', '.join(places_seen[:3]) or str(places['host']),
                   'найдено ' + str(len(rows)) if places_seen else 'нет сессий [unicore] из HOST'))
    sessions.extend(rows); other += hidden
    sessions.sort(key=lambda s: s.updated, reverse=True)
    shown = sessions[:limit]
    final = []
    for row in shown:
        if row.count is None and row.kind in ('claude-jsonl', 'codex-jsonl'):
            count = _approx_count(row.path, _claude_count_line if row.kind == 'claude-jsonl' else _codex_count_line)
            row = NativeSession(row.source, row.key, row.kind, row.path, row.session_id, row.title, row.updated,
                                count, row.cwd, row.extra)
        final.append(row)
    return Discovery(tuple(final), tuple(looked), other, unbound, tuple(errors))


def _iso_epoch(text):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _unicore_text(body):
    """(role, text) of one stored [unicore] message, or None (tool calls and results are not carried over)."""
    try:
        message = json.loads(body)
    except (TypeError, ValueError):
        return None
    role, content = message.get('role'), message.get('content')
    if role not in ('user', 'assistant'):
        return None
    if isinstance(content, list):
        content = '\n'.join(part.get('text', '') for part in content if isinstance(part, dict) and part.get('type') == 'text')
    if not isinstance(content, str) or not content.strip():
        return None
    return role, _clip(content)


def _discover_host(base, project, all_projects):
    ""
    rows, hidden, places = [], 0, []
    for state in host_states(base)[:40]:
        path = state / 'sessions.sqlite3'
        if not path.is_file() or path.is_symlink():
            continue
        places.append(str(path))
        with _ReadOnlyDB(str(path)) as db:
            if 'v2_sessions' not in db.tables():
                continue
            found = db.db.execute(
                'SELECT s.id, s.root, s.updated_at, (SELECT count(*) FROM v2_messages m WHERE m.session_id=s.id) '
                'FROM v2_sessions s WHERE s.parent_id IS NULL ORDER BY s.updated_at DESC LIMIT ?', (SCAN_FILES,)).fetchall()
            for ident, root, updated, count in found:
                if not count:
                    continue
                if not all_projects and not _same_dir(root, str(project)):
                    hidden += 1
                    continue
                title = ''
                for (body,) in db.db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT 12', (ident,)):
                    item = _unicore_text(body)
                    if item and item[0] == 'user':
                        title = _short(item[1])
                        break
                rows.append(NativeSession('host', 'host:' + str(path) + ':' + ident, 'unicore-sqlite', str(path),
                                          ident, title or 'Сессия ' + ident[:8], _iso_epoch(updated), count, root or ''))
    return rows, hidden, places


def read_unicore_db(session):
    with _ReadOnlyDB(session.path) as db:
        bodies = [row[0] for row in db.db.execute('SELECT body FROM v2_messages WHERE session_id=? ORDER BY seq LIMIT ?',
                                                   (session.session_id, MAX_RECORDS))]
    messages = [item for item in map(_unicore_text, bodies) if item]
    skipped = len(bodies) - len(messages)
    warnings = ['Шаги инструментов не переносятся: {} записей пропущено, перенесены ваши сообщения и ответы.'.format(skipped)] if skipped else []
    return messages, (), warnings


def read_session(session):
    """Text records of one native session: (records, attachments, warnings). Raises NativeImportError."""
    try:
        if session.kind == 'claude-jsonl':
            result = read_claude(session.path)
        elif session.kind == 'codex-jsonl':
            result = read_codex(session.path)
        elif session.kind == 'opencode-json':
            result = read_opencode_json(session)
        elif session.kind == 'opencode-sqlite':
            result = read_opencode_db(session)
        elif session.kind == 'hermes-sqlite':
            result = read_hermes_db(session)
        elif session.kind == 'hermes-jsonl':
            result = read_hermes_jsonl(session.path)
        elif session.kind == 'unicore-sqlite':
            result = read_unicore_db(session)
        else:
            raise NativeImportError('Неизвестный источник: ' + str(session.kind))
    except NativeImportError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
        raise NativeImportError('Формат {} не распознан или файл недоступен: {} ({})'.format(
            session.badge, session.path, type(exc).__name__)) from exc
    messages, attachments, warnings = result
    if not messages:
        raise NativeImportError('В сессии нет текста сообщений для импорта: ' + session.path)
    warnings = list(warnings)
    if len(messages) > MAX_MESSAGES:
        warnings.append('Сообщений {}; оставлены последние {}.'.format(len(messages), MAX_MESSAGES))
        messages = messages[-MAX_MESSAGES:]
    warnings.append('Источник: {} · {}'.format(session.badge, session.path))
    return tuple(messages), attachments, tuple(warnings)


def default_start(messages, max_chars=MAX_CHARS):
    """First message of the newest tail that fits in the preview budget (JSON overhead included)."""
    used, start = 200, len(messages)
    for index in range(len(messages) - 1, -1, -1):
        role, text = messages[index]
        # Inside the indented archive array every record gains 2 spaces on 4 lines and ',\n'.
        cost = len(json.dumps({'archived_role': role, 'text': text}, ensure_ascii=False, indent=2)) + 12
        if used + cost > max_chars and start < len(messages):
            break
        used += cost
        start = index
    return start


def preview_native(session, records, attachments, warnings, *, start=None, stop=None):
    """ImportPreview of an already-read session; default selection is the newest tail that fits."""
    if start is None:
        start = default_start(records[:stop] if stop else records)
    extra = list(warnings)
    if start > 0 and stop is None:
        extra.append('По умолчанию выбраны последние {} из {} сообщений (лимит {} символов). Диапазон можно изменить.'
                     .format(len(records) - start, len(records), MAX_CHARS))
    return preview_records(list(records), source=session.source, warnings=extra, attachments=attachments,
                           start=start, stop=stop)


def parse_range(text, total):
    """'a-b' (1-based, inclusive) → (start, stop) zero-based; '' → (None, None)."""
    text = (text or '').strip().replace('–', '-').replace('—', '-')
    if not text:
        return None, None
    match = re.fullmatch(r'(\d*)\s*-\s*(\d*)|(\d+)', text)
    if not match:
        raise ValueError('Диапазон: «A-B», «A-» или «-B», номера от 1 до {}.'.format(total))
    if match.group(3):
        first = last = int(match.group(3))
    else:
        first = int(match.group(1)) if match.group(1) else 1
        last = int(match.group(2)) if match.group(2) else total
    if not 1 <= first <= last <= total:
        raise ValueError('Диапазон вне 1–{}.'.format(total))
    return first - 1, last


def describe_when(epoch):
    if not epoch:
        return 'дата неизвестна'
    return time.strftime('%Y-%m-%d %H:%M', time.localtime(epoch))
