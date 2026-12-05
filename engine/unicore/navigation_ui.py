"""Local searchable navigation. Display rows never grant execution authority."""
import os
import threading
from .terminal_ui import clean



# led from a phone (`unicore remote`): «another window» is the computer's own
BUSY_REMOTE = ('эта сессия сейчас открыта на самом компьютере (в окне unicore или unicore pro) — переключитесь там на другую '
               'сессию или закройте окно, и откройте её здесь; или начните новую')


def navigation_refusal(exc):
    """Why a session did not open, in words — not «изменились/заняты» for every reason."""
    text = str(exc)
    reasons = (
        ('live owner', 'текущая сессия ждёт разбора (/recover) или идёт задача — дождитесь её конца'),
        ('held by another owner', BUSY_REMOTE if os.environ.get('UNICORE_REMOTE') == '1' else 'эта сессия открыта в другом окне Unicore — закройте его и повторите'),
        ('Key for the session model', 'сессия сделана на модели, для которой здесь нет ключа (' + text.rsplit(': ', 1)[-1] + '): введите его в /models'),
        ('office or HOST', 'сессия принадлежит офису HOST — откройте её из HOST'),
        ('another HOST model', 'сессия сделана на другой модели или другом поде HOST — откройте её, запустив ту модель'),
        ('source differs', 'сессия записана в старом формате без сведений о модели — её не открыть; история видна в /history'),
        ('scope changed', 'сессия изменилась, пока был открыт список — откройте /sessions заново'),
        ('Selected session changed', 'сессия изменилась, пока был открыт список — откройте /sessions заново'),
        ('Selected database changed', 'журнал сессий изменился — откройте /sessions заново'),
        ('Navigation scope is unavailable', 'в этом режиме (офис HOST, импорт контекста) переход к другой сессии недоступен'),
        ('already prepared', 'переход уже выполняется'),
        ('Cannot safely read session catalog', 'журнал сессий сейчас занят другим окном (HOST или второй [unicore]) — повторите через пару секунд'),
        ('sidecars exist', 'журнал сессий сейчас записывает другое окно — повторите через пару секунд'),
    )
    for needle, words in reasons:
        if needle in text:
            return 'Сессия не открыта: ' + words + '. Ничего не изменено.'
    return 'Сессия не открыта: ' + (text[:200] or type(exc).__name__) + '. Ничего не изменено; откройте /sessions заново.'


# the conversation itself is fine, so it is continued on the model of this window instead of being refused (28.11:
# «сессия с херетик юникора на обычный тупо не передалась»).
OTHER_MODEL = ('office or HOST', 'another HOST model', 'source differs', 'Key for the session model')


def _prepare_retrying(prepare, action, selection, draft):
    """A busy session journal (another window writing) is waited out twice before it becomes a refusal."""
    import time
    for attempt in range(3):
        try:
            return prepare(action, selection, draft)
        except Exception as exc:  # noqa: BLE001 - only the busy-journal refusals are retried
            busy = 'Cannot safely read session catalog' in str(exc) or 'sidecars exist' in str(exc)
            if not busy or attempt == 2:
                raise
            time.sleep(0.6)


def other_model(exc):
    return any(needle in str(exc) for needle in OTHER_MODEL)

class NavigationUI:
    def office_window(self):
        ""
        return bool(getattr(self.args, 'office_config', None)) and getattr(self.args, '_managed_layout', None) is None

    def navigation_blocker(self, opening=False):
        if getattr(self,'pending_file_attachment',None) is not None:
            return 'Сначала уберите файловое вложение через @ + Tab; оно не переносится между сессиями.'
        if self.state.busy or self.state.closing or self.pending is not None:
            return 'Дождитесь завершения работы и ответьте на подтверждение.'
        if (self.pending_import is not None or getattr(self.args, '_pending_import', None) is not None
                or getattr(getattr(self.terminal, 'office_context', None), 'pending', None) is not None):
            return 'Сначала явно отмените ожидающий импорт: /import clear или /import-office clear. Контекст не переносится.'
        # project, same state, same model (cli.prepare_navigation). The office and a managed workspace do not.
        if getattr(self.args, '_managed_layout', None) is not None or (self.office_window() and not opening):
            return ('Это офис HOST: новый разговор и смена папки — через HOST (Ctrl+Q → его меню). Любую '
                    'сессию можно продолжить здесь: /sessions или /resume.')
        if getattr(self, 'claude_selected', False):
            return 'Claude experimental отключён; сначала явно вернитесь к прежней модели.'
        if self.agent is not None:
            try:
                view = self.agent.action_recovery_view()
                if not isinstance(view, dict) or view.get('blocked'):
                    return 'Сначала разберите незавершённую работу через /recover. Автоповтор запрещён.'
            except Exception:
                return 'Не удалось проверить текущую сессию; переход недоступен.'
        return ''

    def _search_dialog(self, *, title, rows, choose, footer='', extra=(), body_extra=(), query='', on_search=None):
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea, RadioList, Label
        from prompt_toolkit.layout import HSplit
        search = TextArea(text=query, multiline=False, height=1, prompt=' Поиск: ')
        choices = RadioList([(None, 'Нет результатов')])
        # Rows: immutable identifier, display label, searchable metadata only.
        snapshot = tuple(rows)
        applied_query = query
        def refresh(_=None):
            query = search.text.casefold().strip()
            if on_search is None:
                values = [(key, label) for key, label, haystack in snapshot if query in haystack.casefold()]
            else:
                values = [(key,label) for key,label,_ in snapshot] if search.text == applied_query else []
            choices.values = values or [(None, 'Запрос изменён: Enter — найти' if on_search is not None and search.text != applied_query else 'Нет результатов')]
            choices.current_value = choices.values[0][0]
            choices._selected_index = 0
            self.app.invalidate()
        search.buffer.on_text_changed += refresh
        # ↑/↓ in the search line move through the list (29.11: in «Где работаем?» the arrow did nothing and Enter took
        # the first row); Enter takes the highlighted row.
        from prompt_toolkit.key_binding import KeyBindings
        keys = KeyBindings()
        def step(delta):
            values = choices.values
            if not values or values[0][0] is None:
                return
            index = max(0, min(len(values) - 1, choices._selected_index + delta))
            choices._selected_index = index
            choices.current_value = values[index][0]
            self.app.invalidate()
        keys.add('down')(lambda event: step(1))
        keys.add('up')(lambda event: step(-1))
        keys.add('pagedown')(lambda event: step(8))
        keys.add('pageup')(lambda event: step(-8))
        search.control.key_bindings = keys
        def selected():
            if self.picker is not modal or self.pending is not None:
                return
            value = choices.current_value
            if value is not None:
                choose(value)
        # A click on a row does what Enter does (5.12: «клацать настройки»): the list's own click only marked it.
        marked = choices._handle_enter
        def clicked():
            marked()
            selected()
        choices._handle_enter = clicked
        modal = dialog(title=title, body=HSplit([search, *body_extra, choices, Label(footer)]),
                       buttons=[button('Выбрать', handler=selected), *extra,
                                button('Отмена', handler=self.close_theme_picker)], with_background=True)
        search.buffer.accept_handler = lambda _: (on_search(search.text) if on_search is not None else selected()) or True
        self.search_input, self.search_choices = search, choices
        self.search_modal = modal
        self.picker = modal
        self._picker_floats = modal      # over the conversation, like the model menu
        refresh()
        self.app.layout.focus(search); self.app.invalidate()
        return choices

    def open_command_palette(self):
        from .commands import COMMANDS
        if self.pending is not None or self.picker is not None or self.state.closing:
            return
        context = self.command_context()
        rows = []
        for spec in COMMANDS:
            if spec.name == '/goal' and not context.goal_available:
                continue
            reason = spec.unavailable(context)
            label = spec.name + ' · ' + spec.description + (' — ' + reason if reason else '')
            rows.append((spec.name, clean(label), spec.name + ' ' + ' '.join(spec.aliases) + ' ' + spec.description))
        def choose(name):
            # Closing this exact picker restores normal priority; submit rechecks.
            self.close_theme_picker()
            self.submit(name)
        self._search_dialog(title='Команды', rows=rows, choose=choose,
                            footer='Поиск по имени и описанию. Enter — выбрать; Tab — список/кнопки; Esc — назад. Черновик сохранён.')

    def mirror_start(self, *, report_back=False):
        """In the background: pull older stores and the other side's (Windows ⇄ WSL) history into this state
        (session_mirror). A notice says what came in; /storage shows the details."""
        if getattr(self.args, '_managed_layout', None) is not None:
            return
        state = self.terminal.ui.state_dir
        if state is None or getattr(self, '_mirror_thread', None) is not None and self._mirror_thread.is_alive():
            return

        def work():
            from . import session_mirror
            try:
                fixed = session_mirror.normalize_roots(state)      # one spelling per project folder first
                legacy = session_mirror.pull_legacy(state)
                other = session_mirror.pull_other(state)
                legacy['normalized'] = fixed
            except Exception as exc:  # noqa: BLE001 - the window works without it
                legacy, other = {}, {'error': str(exc)[:200]}
            self._mirror_report = (legacy, other)
            lines = [line for line in (session_mirror.summary(other),
                     ('Подтянуто из старых папок [unicore]: сессий %d%s.' % (legacy.get('added', 0) + legacy.get('updated', 0) + legacy.get('forked', 0),
                      ' (%d — отдельными копиями: другое содержимое при том же номере)' % legacy['forked'] if legacy.get('forked') else '')
                      if legacy.get('added') or legacy.get('updated') or legacy.get('forked') else '')) if line]
            fixed = legacy.get('normalized') or {}
            if fixed.get('sessions') or fixed.get('memory'):
                lines.append('Одна папка проекта писалась по-разному (например documents/Documents): объединено бесед %d, '
                             'записей памяти %d.' % (fixed.get('sessions', 0), fixed.get('memory', 0)))
            if report_back:
                self._dispatch(self.show_storage)
            elif lines:
                self._dispatch(lambda: self.notice(' '.join(lines)))
        self._mirror_thread = threading.Thread(target=work, daemon=True)
        self._mirror_thread.start()

    def show_storage(self):
        """/storage: where this window keeps sessions, what the other side and the older stores gave."""
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea
        from . import session_mirror
        state = self.terminal.ui.state_dir
        lines = []
        side = 'WSL' if session_mirror.in_wsl() else ('Windows' if os.name == 'nt' else 'этот компьютер')
        lines.append('Хранилище этого окна (' + side + '): ' + str(state))
        db = os.path.join(str(state), 'sessions.sqlite3') if state else ''
        try:
            import sqlite3
            with sqlite3.connect('file:' + db + '?mode=ro', uri=True, timeout=5) as conn:
                total = conn.execute('SELECT count(*) FROM v2_sessions WHERE parent_id IS NULL').fetchone()[0]
                here = conn.execute('SELECT count(*) FROM v2_sessions WHERE parent_id IS NULL AND root=?', (str(self.project),)).fetchone()[0]
            lines.append('Бесед: %d, в этом проекте: %d. Резервные копии: %s' % (total, here, os.path.join(str(state), 'backups')))
        except Exception as exc:  # noqa: BLE001 - a report, not a check
            lines.append('Журнал сессий не прочитан: ' + str(exc)[:160])
        legacy, other = getattr(self, '_mirror_report', ({}, {}))
        if not other and state is not None:
            other = (session_mirror._ledger(state) or {}).get('last') or {}
            legacy = (session_mirror._ledger(state) or {}).get('legacy_last') or {}
        lines.append('')
        if other.get('other'):
            o = other['other']
            sessions = other.get('sessions') or {}
            lines.append('Другая сторона (' + ('Windows' if o['kind'] == 'windows' else 'WSL') + '): ' + o['state'])
            lines.append('  подтянуто бесед: новых %d, обновлено %d, отдельными копиями %d, уже были %d; памяти %d, скиллов %d, папок %d'
                         % (sessions.get('added', 0), sessions.get('updated', 0), sessions.get('forked', 0), sessions.get('same', 0),
                            other.get('memory', 0), other.get('skills', 0), other.get('folders', 0)))
        else:
            lines.append('Другая сторона (Windows/WSL): ' + (other.get('error') or 'ещё не проверялась'))
        if other.get('error') and other.get('other'):
            lines.append('  ошибка: ' + other['error'])
        for store in legacy.get('stores') or ():
            lines.append('Старая папка ' + store['path'] + ': новых %d, обновлено %d, копиями %d, уже были %d'
                         % (store['added'], store['updated'], store['forked'], store['same']))
        if legacy.get('error'):
            lines.append('Старые папки: ' + legacy['error'])
        lines += ['', 'HOST и [unicore] в WSL пишут в одно хранилище. [unicore] в Windows и в WSL при каждом запуске '
                  'подтягивают историю друг друга (сессии с одинаковым номером, но разным содержимым сохраняются обе). '
                  'Перед изменениями журнал копируется в backups.']
        body = TextArea(text='\n'.join(lines), read_only=True, scrollbar=True, wrap_lines=True)
        self.picker = dialog(title='Хранилище сессий', body=body,
                             buttons=[button('Подтянуть сейчас', handler=lambda: (self.close_theme_picker(), self.mirror_start(report_back=True))),
                                      button('Закрыть', handler=self.close_theme_picker)], with_background=True)
        self._picker_floats = self.picker
        self.app.layout.focus(body); self.app.invalidate()

    def folders_start(self):
        ""
        if getattr(self.args, '_managed_layout', None) is not None:
            return
        state = self.terminal.ui.state_dir
        if state is None:
            return
        later = getattr(self.args, '_continue_sid', None)
        if later:
            # «Продолжить» found the newest session of this project on another model (cli._open_or_create_session):
            # offer to continue it here — one Enter in the preview.
            self.args._continue_sid = None
            if later != self.session_id:
                self.loop.call_later(0.5, lambda: self.continue_on_this_model(later)
                                     if self.picker is None and self.pending is None else None)
        from . import folders
        host = (self.agent is not None and self.managed_session()) or bool(getattr(self.args, 'office_config', None))
        folders.remember(state, self.project, 'host' if host else 'unicore')
        from .host_office import resume as office_resume
        office_resume(self)
        try:
            from .llama_ui import start_on_open
            start_on_open(self)                     # your own llama-server: started and kept (llama_server.py)
        except Exception:  # noqa: BLE001 - never blocks the window
            pass
        self.mirror_start()
        if os.environ.pop('UNICORE_CHOOSE_FOLDER', '') == '1' and not self.office_window():
            self.loop.call_later(0.2, self.open_start_folders)

    def open_start_folders(self):
        """«Где работаем?» on the whole screen: up to 9 project tiles in the theme's colours (projects_panel)."""
        if self.picker is not None or self.pending is not None or self.state.closing or self.state.busy:
            return
        from . import folders
        from .projects_panel import Panel, describe
        test = os.environ.get('UNICORE_TEST_PROJECT') or None
        placed, others = folders.panel(self.terminal.ui.state_dir, self.project, test)
        tiles = [(path, who, at, describe(path)) for path, who, at in placed]
        self.projects_panel = Panel(self, tiles, others, test)
        self.picker = self.projects_panel.container()
        self._picker_floats = None                  # the whole screen, not a dialog over the conversation
        self.app.layout.focus(self.picker); self.app.invalidate()

    def panel_stay(self):
        here = os.path.basename(str(self.project).rstrip('/\\')) or str(self.project)
        self.projects_panel = None
        self.close_theme_picker()
        self.notice('Работаем в «' + here + '».')

    def panel_open_folder(self, path):
        if os.path.realpath(str(path)) == os.path.realpath(str(self.project)):
            self.panel_stay(); return
        from .connections import validate_project
        try:
            self.project_target = str(validate_project(path))
        except ValueError as exc:
            self.notice(str(exc)); return
        self.projects_panel = None
        self.confirm_project()

    def panel_others(self, others):
        """Projects not on a tile: the one picked takes the place of the tile used longest ago next time."""
        from .tui import button
        from .folders import label
        test = os.environ.get('UNICORE_TEST_PROJECT') or None
        rows = [(p, clean(label(p, who, self.project, test)), p + ' ' + who) for p, who in others]
        self._search_dialog(title='Другие проекты', rows=rows, choose=self.panel_open_folder,
                            footer='Выбранный встанет на место плитки, которой дольше всех не пользовались.',
                            extra=[button('К плиткам', handler=lambda: (self.close_theme_picker(), self.open_start_folders()))])

    def open_projects(self):
        if self.navigation_blocker() or (self.agent is not None and self.office_window()):
            self.open_navigation('projects'); return
        self.open_start_folders()

    def resume_latest(self, query=''):
        """/resume: the newest earlier session of this project, straight to its «Открыть?» preview.
        /resume TEXT searches by SID or name instead."""
        reason = self.navigation_blocker(opening=True)
        if reason:
            self.notice(reason); return False
        # /resume TEXT: the newest session whose first phrase (or SID) has the text — the catalog search alone
        # matched only SID and saved names, so «/resume Первая задача» found nothing (25.11).
        self.open_navigation('sessions', latest=True, match=query)
        return True

    def open_navigation(self, category='sessions', *, cursor=None, trail=(), query='', latest=False, simple=False, match=''):
        from .tui import button, dialog
        from prompt_toolkit.widgets import Label
        if self.pending is not None or self.state.closing:
            return
        if getattr(self, 'navigation_thread', None) is not None and self.navigation_thread.is_alive():
            self.notice('Предыдущее локальное чтение ещё завершается.'); return
        loading = dialog(title='Проекты и сессии', body=Label('Чтение сохранённых локальных метаданных…'),
                         buttons=[button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.picker = loading
        self._picker_floats = loading
        project, sid, agent = self.project, self.session_id, self.agent
        state_dir = self.terminal.ui.state_dir
        def same():
            return (self.project == project and self.session_id == sid and self.agent is agent
                    and self.terminal.ui.state_dir == state_dir)
        if category == 'sessions':
            self.navigation_cursor, self.navigation_trail, self.navigation_query = cursor, tuple(trail), query
        self.app.layout.focus(loading); self.app.invalidate()
        names = {}
        def work():
            try:
                if state_dir is None:
                    result = () if category == 'projects' else None
                elif category == 'projects':
                    from .folders import listing
                    result = tuple(listing(state_dir, project, os.environ.get('UNICORE_TEST_PROJECT') or None))
                else:
                    from .session_catalog import discover_sessions
                    result = discover_sessions(state_dir, project=project, cursor=cursor, query=query)
                    try:
                        from .sessions_picker import titles
                        names.update(titles(state_dir, [row.session_id for row in result.rows]))
                    except Exception:     # noqa: BLE001 - names are a convenience; the list still works
                        pass
                error = False
            except Exception:
                result, error = None, True
            def done():
                if self.picker is not loading or self.pending is not None or self.state.closing or not same():
                    return
                if error:
                    self.close_theme_picker(); self.notice('Поиск не завершён: лимит чтения, изменённая граница или недоступные метаданные. Это не отсутствие совпадений. Откройте /sessions заново.'); return
                if latest and self._open_latest(result, names, match):
                    return
                if latest and match:
                    self.close_theme_picker(); return     # nothing found: the notice says so, no list in the way
                if simple and category == 'sessions' and cursor is None and not query:
                    from .sessions_picker import open_sessions
                    open_sessions(self, result, names); return
                self._show_navigation(category, result)
            self._dispatch(done)
        self.navigation_thread = threading.Thread(target=work, daemon=True)
        self.navigation_thread.start()

    def _show_navigation(self, category, result):
        from .tui import button
        import os
        if category == 'projects':
            from .folders import label
            test = os.environ.get('UNICORE_TEST_PROJECT') or None
            rows = [(p, clean(label(p, who, self.project, test)), p + ' ' + who) for p, who in result]
            def choose(path):
                reason = self.navigation_blocker()
                if reason: self.notice(reason); return
                self.preview_project(path)
            self.project_choices = self._search_dialog(title='Проекты и сессии · Проекты', rows=rows, choose=choose,
                footer='Папки, где работали [unicore] и HOST (общий список). Папки не сканируются.',
                extra=[button('Сессии', handler=lambda:self.open_navigation('sessions')),
                       button('Указать путь', handler=self.project_path_dialog)])
        else:
            self.navigation_rows = {} if result is None else {row.session_id: row for row in result.rows}
            rows = []
            hidden = 0
            for sid, row in self.navigation_rows.items():
                if getattr(row, 'messages', -1) == 0 and sid != self.session_id:
                    hidden += 1      # a launch that crashed or closed before the first message: nothing to open
                    continue
                current = ' · текущая' if sid == self.session_id else ''
                status = {'completed':'завершена', 'pending':'ожидает задачи', 'running':'запуск', 'failed':'ошибка', 'cancelled':'отмена', 'limited':'лимит'}.get(row.status, 'неизвестно')
                label = ((getattr(row,'label',None)+' · ') if getattr(row,'label',None) is not None else '') + sid[:12] + current + ' · сохранено: ' + status + ' · ' + row.updated_at
                if row.selection is None:
                    reason = {'child':'дочерняя сессия', 'managed_or_office':'нужен отдельный запуск HOST', 'unknown':'источник не подтверждён'}.get(row.classification, 'нужен штатный запуск или разбор состояния')
                    label += ' · недоступно: ' + reason
                rows.append((sid, clean(label), sid+' '+(getattr(row,'label',None) or '')))
            from prompt_toolkit.widgets import Button
            from prompt_toolkit.layout import VSplit
            from .session_catalog import MAX_PAGES
            number = getattr(result, 'page_number', 1)
            cursor = getattr(self, 'navigation_cursor', None)
            trail = getattr(self, 'navigation_trail', ())
            following = getattr(result, 'next_cursor', None)
            project, sid, agent, state_dir = self.project, self.session_id, self.agent, self.terminal.ui.state_dir
            applied_query = getattr(self,'navigation_query','')
            def current():
                return (self.picker is modal and self.pending is None and not self.state.closing
                        and self.project==project and self.session_id==sid and self.agent is agent
                        and self.terminal.ui.state_dir==state_dir)
            def find(value):
                if current():self.open_navigation('sessions',query=value)
            def choose_session(selected):
                if current() and self.search_input.text==applied_query:self.preview_session(selected)
            def page(target, history):
                if (self.picker is not self.search_modal or self.search_modal is not modal
                        or self.pending is not None or self.state.closing
                        or self.project != project or self.session_id != sid or self.agent is not agent
                        or self.terminal.ui.state_dir != state_dir or self.search_input.text!=applied_query):
                    return
                self.open_navigation('sessions', cursor=target, trail=history, query=self.search_input.text)
            def older():
                if following is not None:page(following, (*trail,cursor))
            def back():
                if trail:page(trail[-1],trail[:-1])
            def refresh():page(None, ())
            self.navigation_find = find
            self.navigation_older, self.navigation_back, self.navigation_refresh = older, back, refresh
            self.navigation_page = result
            self.navigation_page_buttons = (
                Button('Старее' if following is not None else ('Лимит' if getattr(result,'limit_reached',False) else 'Конец'), handler=older, width=10),
                Button('Назад' if trail else 'Начало', handler=back, width=10),
                Button('Обновить', handler=refresh, width=12))
            footer = 'Страница '+str(number)+' · лимит '+str(MAX_PAGES)+' страниц совпадений.\nSID/имя по всему проекту: Enter — найти; Tab — список.'
            if getattr(result,'limit_reached',False):footer += '\nПоказан предел совпадений; уточните запрос.'
            if hidden:footer += '\nСкрыто пустых сессий (запуски без единого сообщения): '+str(hidden)+'.'
            self._search_dialog(title='Сессии · текущий проект', rows=rows, choose=choose_session,
                footer=footer, query=applied_query, on_search=find,
                body_extra=(VSplit(list(self.navigation_page_buttons),padding=1),),
                extra=[button('Проекты', handler=lambda:self.open_navigation('projects')),
                       button('Новая сессия', handler=self.preview_new_session)])
            modal = self.search_modal

    def _open_latest(self, result, names=None, match=''):
        wanted = ' '.join((match or '').split()).casefold()
        # it is continued on this model instead of /resume silently opening an older one.
        every = [] if result is None else [row for row in result.rows if row.session_id != self.session_id
                                           and getattr(row, 'messages', -1) != 0 and getattr(row, 'classification', '') != 'child']
        if wanted:
            every = [row for row in every if row.session_id.startswith(wanted)
                     or wanted in ' '.join(str((names or {}).get(row.session_id, ('',))[0]).split()).casefold()]
        if every and every[0].selection is None:
            self.navigation_rows = {row.session_id: row for row in result.rows}
            self.continue_on_this_model(every[0].session_id)
            return True
        rows = [] if result is None else [row for row in result.rows
                                          if row.session_id != self.session_id and row.selection is not None]
        if wanted:
            rows = [row for row in rows if row.session_id.startswith(wanted)
                    or wanted in ' '.join(str((names or {}).get(row.session_id, ('',))[0]).split()).casefold()]
        # A session with a conversation first; a launch that never got a task only if there is nothing else. A
        # crashed session is 'pending' too but has messages, so sort by emptiness, not status — otherwise /resume
        # skipped the very session you want to recover (25.11).
        rows.sort(key=lambda row: getattr(row, 'messages', -1) == 0)
        if not rows:
            self.close_theme_picker() if wanted else None
            self.notice(('Сессии с «' + clean(match)[:60] + '» в этом проекте не найдено.' if wanted else
                         'Прошлых сессий в этом проекте не найдено.') + ' /sessions — весь список, сессии других папок — '
                        'там же, кнопка «Проекты».')
            return False
        self.navigation_rows = {row.session_id: row for row in result.rows}
        self.preview_session(rows[0].session_id, focus_open=True)
        return True

    def preview_session(self, sid, focus_open=False):
        reason = self.navigation_blocker(opening=True)
        if reason: self.notice(reason); return
        if self.office_window():
            self.continue_on_this_model(sid); return
        row = getattr(self, 'navigation_rows', {}).get(sid)
        if row is not None and row.selection is None and getattr(row, 'classification', '') != 'child':
            self.continue_on_this_model(sid); return
        if row is None or row.selection is None:
            self.notice('Сессия недоступна для открытия. Используйте её штатный запуск/восстановление.'); return
        if sid == self.session_id:
            self.close_theme_picker(); self.notice('Эта сессия уже открыта.'); return
        self._preview_session_transition('resume', row.selection, focus_open=focus_open,
                                         recoverable=getattr(row, 'recoverable', False))

    def continue_on_this_model(self, sid):
        ""
        from pathlib import Path
        from .native_sessions import NativeSession
        from .sessions_picker import titles
        path = Path(self.terminal.ui.state_dir) / 'sessions.sqlite3'
        try:
            title = titles(self.terminal.ui.state_dir, [sid]).get(sid, ('', 0))[0]
        except Exception:  # noqa: BLE001 - the name is a convenience
            title = ''
        session = NativeSession('unicore', 'unicore:' + str(path) + ':' + sid, 'unicore-sqlite', str(path), sid,
                                ' '.join(title.split())[:120] or 'Сессия ' + sid[:8], 0.0, None, str(self.project))
        self.close_theme_picker()
        self.open_native_import(session)

    def open_session_now(self, selection):
        """Open a session chosen in the list at once (the list itself was the preview)."""
        reason = self.navigation_blocker(opening=True)
        if reason: self.notice(reason); return
        if self.office_window():
            self.continue_on_this_model(selection.session_id); return
        prepare = getattr(self.terminal, 'prepare_navigation', None)
        if not callable(prepare):
            self.notice('Этот запуск не поддерживает переход между сессиями.'); return
        try:
            request = _prepare_retrying(prepare, 'resume', selection, self.editor.text)
        except Exception as exc:
            if other_model(exc):
                self.continue_on_this_model(selection.session_id); return
            self.close_theme_picker(); self.notice(navigation_refusal(exc)); return
        try:
            self.exit_with_draft(result={'navigation': request})
        except BaseException:
            request.close()
            raise

    def preview_new_session(self):
        reason = self.navigation_blocker()
        if reason: self.notice(reason); return
        if self.agent is None:
            self.notice('Сначала явно выберите модель через /models. Сессия не создана.'); return
        self._preview_session_transition('new', None)

    def _preview_session_transition(self, action, selection, focus_open=False, recoverable=False):
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea
        if action == 'new':
            text = ('Новый разговор с чистого листа. Нынешний сохранится — вернуться: /resume.\n'
                    'Модель та же; разрешения начинаются заново.')
        else:
            title, count = '', 0
            try:
                from .sessions_picker import titles
                title, count = titles(self.terminal.ui.state_dir, [selection.session_id]).get(selection.session_id, ('', 0))
            except Exception:  # noqa: BLE001 - the name is a convenience
                pass
            text = ('«' + clean(' '.join(title.split()))[:200] + '»\n' if title else '') + \
                   ('Сообщений: %d · ' % count if count else '') + 'сессия ' + selection.session_id[:12] + '\n' + \
                   ('Эта сессия прервалась посреди работы (вылет/закрытие). Откроется её история, и сразу появится '
                    '«⚠ Нужен разбор: /recover» — разберите незавершённое действие, прежде чем писать дальше.'
                    if recoverable else
                    'Откроется её история; модель не вызывается, пока вы не напишете. Разрешения начинаются заново.')
        preview = TextArea(text=text, read_only=True, scrollbar=False, wrap_lines=True)
        def confirm():
            if self.picker is not modal or self.pending is not None:
                return
            # A phone (tmux on Clicks) is narrower than 60 columns: the preview there is still read before Enter.
            size = self.app.output.get_size()
            if size.columns < 30 or size.rows < 10:
                self.notice('Окно слишком мало для просмотра сессии (нужно хотя бы 30×10). Переход не выполнен.'); return
            reason = self.navigation_blocker()
            if reason: self.notice(reason); return
            prepare = getattr(self.terminal, 'prepare_navigation', None)
            if not callable(prepare):
                self.notice('Этот запуск не поддерживает безопасный переход сессии.'); return
            try:
                request = _prepare_retrying(prepare, action, selection, self.editor.text)
            except Exception as exc:
                if action == 'resume' and other_model(exc):
                    self.continue_on_this_model(selection.session_id); return
                self.close_theme_picker(); self.notice(navigation_refusal(exc)); return
            try:
                self.exit_with_draft(result={'navigation': request})
            except BaseException:
                request.close()
                raise
        cancel = button('Отмена', handler=self.close_theme_picker)
        accept = button('Создать' if action == 'new' else 'Открыть', handler=confirm)
        modal = dialog(title='Новая сессия?' if action == 'new' else 'Открыть сессию?', body=preview,
                       buttons=[cancel, accept], with_background=False, preferred_width=76)
        self._picker_floats = modal           # over the conversation, like the model menu
        self.navigation_confirmation = modal
        self.navigation_confirm = confirm
        # /new keeps the current session saved, so Enter creates the new one; opening elsewhere follows focus_open.
        self.picker = modal; self.app.layout.focus(accept if (focus_open or action == 'new') else cancel); self.app.invalidate()
