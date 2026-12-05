"""/diff: what changed in the project since the last commit — a list of files, then one file's changes.

Read-only and local: nothing is sent to the model. Git runs with every way a repository could start its own
programs turned off (fsmonitor, hooks, clean/smudge/process filters, external diff, textconv, submodules), so
opening a foreign repository is safe. `/diff путь` opens one file at once.
"""
import os
import re
import shutil
import subprocess

EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'
OUTPUT_LIMIT = 512 * 1024          # one file's diff shown at most
UNTRACKED_LIMIT = 256 * 1024       # a new file shown at most
FILES_LIMIT = 2000
STATUS_WORDS = {'M': 'изменён', 'A': 'добавлен', 'D': 'удалён', 'R': 'переименован', 'C': 'скопирован',
                'T': 'сменил тип', 'U': 'конфликт', '?': 'новый'}


class ChangesError(Exception):
    pass


def find_git(project=None):
    """The git program from PATH, never one lying inside the project (or the current folder): on Windows the
    current folder is searched first, so a repository could otherwise bring its own «git.bat». None if absent."""
    banned = [os.path.realpath(str(folder)) for folder in (project, os.getcwd()) if folder]

    def outside(path):
        real = os.path.realpath(path)
        return not any(real == folder or real.startswith(folder + os.sep) for folder in banned)
    found = shutil.which('git')
    if found and outside(found):
        return found
    names = ['git.exe', 'git.cmd', 'git.bat', 'git'] if os.name == 'nt' else ['git']
    for folder in os.environ.get('PATH', '').split(os.pathsep):
        if not folder or not os.path.isabs(folder):
            continue
        for name in names:
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK) and outside(candidate):
                return candidate
    return None


def _git_binary(project=None):
    git = find_git(project)
    if not git:
        raise ChangesError('Git не найден: /diff показывает изменения только в git-репозитории.')
    return git


def _run(top, args, *, overrides=(), limit=OUTPUT_LIMIT, check=True, timeout=15):
    """git with no way for the repository to run its own programs; returns (stdout, truncated)."""
    command = [_git_binary(top), '-C', str(top), '--no-pager', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
               '-c', 'diff.external=', '-c', 'core.quotepath=false', '-c', 'color.ui=false', *overrides, *args]
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_PAGER='cat', PAGER='cat', LC_ALL='C')
    env.pop('GIT_EXTERNAL_DIFF', None)
    try:
        done = subprocess.run(command, capture_output=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ChangesError('Git не ответил за %d секунд: репозиторий слишком большой для просмотра здесь.' % timeout) from None
    except OSError as exc:
        raise ChangesError('Git не запустился: ' + str(exc)[:160]) from None
    if check and done.returncode != 0:
        message = done.stderr.decode('utf-8', 'replace').strip().splitlines()
        raise ChangesError('Git: ' + (message[-1] if message else 'код ' + str(done.returncode)))
    out = done.stdout
    return out[:limit].decode('utf-8', 'replace'), len(out) > limit


def _filter_overrides(top):
    """Every filter the repository configures, emptied: `git diff` and `git status` would run them otherwise."""
    out, _ = _run(top, ['config', '-z', '--get-regexp', r'^filter\.'], check=False)
    names = set()
    for entry in out.split('\0'):
        key = entry.split('\n', 1)[0]
        match = re.match(r'^filter\.(.+)\.(clean|smudge|process|required)$', key, re.IGNORECASE)
        if match:
            names.add(match.group(1))
    overrides = []
    for name in sorted(names):
        for part in ('clean', 'smudge', 'process'):
            overrides += ['-c', 'filter.%s.%s=' % (name, part)]
        overrides += ['-c', 'filter.%s.required=false' % name]
    return overrides


class Repository:
    def __init__(self, project):
        self.project = os.path.realpath(str(project))
        out, _ = _run(self.project, ['rev-parse', '--show-toplevel'], check=False)
        top = out.strip()
        if not top:
            raise ChangesError('Папка проекта не под git: /diff показывает изменения только в git-репозитории. '
                               'Правки агента откатывает /undo.')
        self.top = os.path.realpath(top)
        rel = os.path.relpath(self.project, self.top)
        self.pathspec = [] if rel == '.' else [rel]
        self.overrides = _filter_overrides(self.top)
        head, _ = _run(self.top, ['rev-parse', '--verify', '-q', 'HEAD'], check=False)
        self.base = head.strip() or EMPTY_TREE

    def git(self, *args, limit=OUTPUT_LIMIT):
        return _run(self.top, list(args), overrides=self.overrides, limit=limit)

    def changes(self):
        """[{path, status, added, removed}] since the last commit, staged or not, plus new files."""
        status, _ = self.git('status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=all',
                             '--', *self.pathspec, limit=8 * 1024 * 1024)
        rows, entries, skip = [], status.split('\0'), False
        for entry in entries:
            if skip:
                skip = False
                continue
            if len(entry) < 4:
                continue
            code, path = entry[:2], entry[3:]
            if 'R' in code or 'C' in code:
                skip = True                     # the old name follows in the next entry
            letter = '?' if code == '??' else next((c for c in code if c not in ' ?!'), 'M')
            if code == '!!':
                continue
            rows.append({'path': path, 'status': letter, 'added': None, 'removed': None})
        counts, _ = self.git('diff', '--no-ext-diff', '--no-textconv', '--ignore-submodules=all', '--numstat', '-z',
                             self.base, '--', *self.pathspec, limit=8 * 1024 * 1024)
        numbers = {}
        parts = counts.split('\0')
        index = 0
        while index < len(parts):
            fields = parts[index].split('\t')
            if len(fields) == 3 and fields[2]:
                numbers[fields[2]] = fields[:2]
            elif len(fields) == 3 and index + 2 < len(parts):   # a rename: the two names follow
                numbers[parts[index + 2]] = fields[:2]
                index += 2
            index += 1
        rows.sort(key=lambda row: row['path'])
        more = len(rows) > FILES_LIMIT
        rows = rows[:FILES_LIMIT]
        for row in rows:
            added, removed = numbers.get(row['path'], (None, None))
            if row['status'] == '?':
                added, removed = _count_lines(os.path.join(self.top, row['path'])), '0'
            row['added'], row['removed'] = added, removed
        return rows, more

    def file_diff(self, path, status):
        """Lines of one file's changes (unified diff, or the whole new file as added lines)."""
        if status == '?':
            full = os.path.join(self.top, path)
            try:
                with open(full, 'rb') as handle:
                    data = handle.read(UNTRACKED_LIMIT + 1)
            except OSError as exc:
                raise ChangesError('Файл не читается: ' + str(exc)) from None
            if b'\0' in data[:8192]:
                return ['Новый двоичный файл, %d байт: содержимое не показывается.' % os.path.getsize(full)]
            text = data[:UNTRACKED_LIMIT].decode('utf-8', 'replace')
            lines = ['@@ новый файл, ещё не в git @@'] + ['+' + line for line in text.splitlines()]
            if len(data) > UNTRACKED_LIMIT:
                lines.append('… файл длиннее 256 КБ, показано начало')
            return lines
        out, truncated = self.git('diff', '--no-ext-diff', '--no-textconv', '--ignore-submodules=all', '-M',
                                  self.base, '--', path)
        lines = out.splitlines()
        if not lines:
            lines = ['Текстовых изменений нет (поменялись только права файла или двоичное содержимое).']
        if truncated:
            lines.append('… изменения длиннее 512 КБ, показано начало')
        return lines


def _count_lines(path):
    try:
        with open(path, 'rb') as handle:
            data = handle.read(UNTRACKED_LIMIT + 1)
    except OSError:
        return '?'
    if b'\0' in data[:8192]:
        return '-'
    return str(data.count(b'\n') + (0 if data.endswith(b'\n') or not data else 1))


def _style(line):
    if line.startswith('+++') or line.startswith('---') or line.startswith('diff --git') or line.startswith('index '):
        return 'class:diff.head'
    if line.startswith('@@'):
        return 'class:diff.head bold'
    if line.startswith('+'):
        return 'class:diff.add'
    if line.startswith('-'):
        return 'class:diff.del'
    return ''


def _label(row, width):
    added, removed = row['added'], row['removed']
    counts = 'двоичный' if added == '-' else ('+%s −%s' % (added or '0', removed or '0'))
    word = STATUS_WORDS.get(row['status'], 'изменён')
    left = '%-12s %s' % (word, row['path'])
    room = max(10, width - len(counts) - 4)
    if len(left) > room:
        left = left[:room - 1] + '…'
    return left.ljust(room) + '  ' + counts


class _Scroller:
    """A focusable list or text that scrolls by itself: a selected row (list) or a top line (text)."""

    def __init__(self, lines, *, selectable, on_enter=None, on_escape=None):
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        self.lines, self.selectable, self.index, self.top = lines, selectable, 0, 0
        keys = KeyBindings()

        def move(delta):
            if self.selectable:
                self.index = max(0, min(len(self.lines) - 1, self.index + delta))
                height = self._height()
                if self.index < self.top:
                    self.top = self.index
                elif self.index >= self.top + height:
                    self.top = self.index - height + 1
            else:
                self.top = max(0, min(max(0, len(self.lines) - self._height()), self.top + delta))

        for key, delta in (('up', -1), ('down', 1), ('k', -1), ('j', 1)):
            keys.add(key)(lambda event, delta=delta: move(delta))
        keys.add('pageup')(lambda event: move(-max(1, self._height() - 1)))
        keys.add('pagedown')(lambda event: move(max(1, self._height() - 1)))
        keys.add(' ')(lambda event: move(max(1, self._height() - 1)))
        keys.add('home')(lambda event: move(-len(self.lines)))
        keys.add('end')(lambda event: move(len(self.lines)))
        if on_enter is not None:
            keys.add('enter')(lambda event: on_enter(self.index))
        if on_escape is not None:
            keys.add('escape', eager=True)(lambda event: on_escape())
        self.control = FormattedTextControl(self._fragments, focusable=True, key_bindings=keys, show_cursor=False)
        rows = len(lines) + 1           # a short list or report takes a short window; a long one is capped by the screen
        self.window = Window(self.control, wrap_lines=False, height=Dimension(min=4, preferred=max(4, rows), max=max(4, rows)),
                             always_hide_cursor=True)

    def _height(self):
        info = self.window.render_info
        return max(1, info.window_height if info is not None else 20)

    def _fragments(self):
        rows = []
        for number, (style, text) in enumerate(self.lines[self.top:self.top + 400], self.top):
            if self.selectable and number == self.index:
                style = 'reverse'
            rows.append((style, text + '\n'))
        return rows


def open_changes(tui, argument=''):
    """/diff and /diff путь. Returns True when a panel opened."""
    from prompt_toolkit.layout import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import Dimension
    from .tui import button, dialog
    if tui.picker is not None:
        tui.notice('Сначала закройте открытое окно.')
        return False
    try:
        repo = Repository(tui.project)
        rows, more = repo.changes()
    except ChangesError as exc:
        tui.notice(str(exc))
        return False
    width = max(60, tui.app.output.get_size().columns - 10)

    def publish(panel, focus):
        tui.picker = panel
        tui._picker_floats = panel      # over the conversation, like the model menu
        tui.app.layout.focus(focus)
        tui.app.invalidate()

    def show_file(row, back):
        try:
            lines = repo.file_diff(row['path'], row['status'])
        except ChangesError as exc:
            tui.notice(str(exc))
            return
        text = _Scroller([(_style(line), line.expandtabs(4)) for line in lines], selectable=False,
                         on_escape=back or tui.close_theme_picker)
        counts = '' if row['added'] in (None, '-') else '  +%s −%s' % (row['added'], row['removed'] or '0')
        hint = Window(FormattedTextControl([('class:hint', '↑↓ PgUp/PgDn — прокрутка · Esc — '
                                             + ('к списку' if back else 'закрыть'))]), height=1)
        close = button('Закрыть', handler=tui.close_theme_picker)
        panel = dialog(title=STATUS_WORDS.get(row['status'], 'изменён').capitalize() + ': ' + row['path'] + counts,
                       body=HSplit([hint, text.window]), buttons=[close], with_background=True,
                       preferred_width=width)
        publish(panel, text.window)

    if argument.strip():
        wanted = argument.strip().lstrip('./')
        row = next((r for r in rows if r['path'] == wanted or r['path'].endswith('/' + wanted)), None)
        if row is None:
            tui.notice('В «%s» нет изменений с последнего коммита (или такого файла нет). /diff — все изменённые файлы.'
                       % argument.strip())
            return False
        show_file(row, None)
        return True
    if not rows:
        tui.notice('Изменений нет: рабочая папка совпадает с последним коммитом.' if repo.base != EMPTY_TREE
                   else 'В репозитории ещё нет коммитов и нет файлов.')
        return False
    entries = [('', _label(row, width - 4)) for row in rows]

    def open_list():
        def remember(index):
            tui._changes_index = index
            show_file(rows[index], open_list)
        listing = _Scroller(entries, selectable=True, on_enter=remember, on_escape=tui.close_theme_picker)
        listing.index = min(getattr(tui, '_changes_index', 0), len(rows) - 1)
        added = sum(int(r['added']) for r in rows if (r['added'] or '').isdigit())
        removed = sum(int(r['removed']) for r in rows if (r['removed'] or '').isdigit())
        summary = '%d файл(ов) · +%d −%d с последнего коммита%s · Enter — открыть · Esc — закрыть' % (
            len(rows), added, removed, ' · показаны первые %d' % FILES_LIMIT if more else '')
        hint = Window(FormattedTextControl([('class:hint', summary)]), wrap_lines=True,
                      height=Dimension(min=1, max=2))      # a narrow window wraps the keys instead of cutting them
        close = button('Закрыть', handler=tui.close_theme_picker)
        panel = dialog(title='Изменения проекта', body=HSplit([hint, listing.window]), buttons=[close],
                       with_background=True, preferred_width=width)
        publish(panel, listing.window)

    tui._changes_index = 0
    open_list()
    return True
