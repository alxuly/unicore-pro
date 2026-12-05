"""/import without a path: recent Claude Code / Codex / OpenCode / Hermes sessions of this folder, and
/import memory: a checklist moving durable facts into [unicore]'s memory. Display and consent only; the
reading is in native_sessions.py and memory_import.py, the confirmation path is the existing
confirm_context_import (new session, archive attached to the next explicitly sent task)."""
import threading

from .terminal_ui import clean

IMPORT_KEYWORDS = ('all', 'memory', 'file')


def import_subcommand(command):
    """'/import' → 'picker'; '/import all|memory|file' → that word; anything else → None (a path)."""
    parts = command.split()
    if parts == ['/import']:
        return 'picker'
    if len(parts) == 2 and parts[0] == '/import' and parts[1] in IMPORT_KEYWORDS:
        return parts[1]
    return None


class ImportPickerUI:
    def _import_blocked(self):
        if getattr(self, 'pending_file_attachment', None) is not None:
            return 'Сначала уберите файловое вложение через @ + Tab. Импорт и вложение не объединяются автоматически.'
        if self.state.busy or self.state.closing or self.pending is not None:
            return 'Импорт доступен после завершения задачи.'
        return ''

    def import_command(self, word):
        if word == 'file':
            return self.import_path_dialog()
        if word == 'memory':
            return self.open_memory_import()
        return self.open_import_picker(all_projects=(word == 'all'))

    # ---------------------------------------------------------------------------------- session picker

    def open_import_picker(self, all_projects=False):
        from .tui import button, dialog
        from prompt_toolkit.widgets import Label
        reason = self._import_blocked()
        if reason:
            self.notice(reason); return False
        if getattr(self, 'import_thread', None) is not None and self.import_thread.is_alive():
            self.notice('Предыдущий поиск сессий ещё идёт.'); return False
        loading = dialog(title='Импорт · поиск сессий', body=Label('Читаю сохранённые сессии Claude Code, Codex, OpenCode, Hermes и [unicore] из HOST (только чтение)…'),
                         buttons=[button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.picker = loading
        project = self.project
        self.app.layout.focus(loading); self.app.invalidate()

        def work():
            from .native_sessions import discover
            try:
                result, error = discover(project, all_projects=all_projects), None
            except Exception as exc:          # never crash the interface on a foreign store
                result, error = None, exc

            def done():
                if self.picker is not loading or self.project != project:
                    return
                if error is not None:
                    self.close_theme_picker()
                    self.notice('Поиск сессий не удался: ' + clean(str(error))[:300] + '. /import file — импорт файла.')
                    return
                self._show_import_picker(result, all_projects)
            self._dispatch(done)
        self.import_thread = threading.Thread(target=work, daemon=True)
        self.import_thread.start()
        return True

    def _show_import_picker(self, result, all_projects):
        from .tui import button
        from .native_sessions import describe_when
        self.import_sessions = {row.key: row for row in result.sessions}
        rows = []
        for row in result.sessions:
            count = ('≈' if row.kind in ('claude-jsonl', 'codex-jsonl') else '') + str(row.count) + ' сообщ.' if row.count is not None else 'сообщ. ?'
            where = (' · ' + clean(row.cwd)[-40:]) if all_projects and row.cwd else ''
            label = [('class:topbar.live', ' ' + row.badge + ' '),
                     ('class:hint', ' ' + describe_when(row.updated) + ' · ' + count + where + ' · '),
                     ('', clean(row.title))]
            rows.append((row.key, label, row.badge + ' ' + row.title + ' ' + row.cwd))
        lines = []
        if not result.sessions:
            lines.append('Сессий ' + ('не найдено.' if all_projects else 'для этой папки не найдено: ' + self.project))
        lines.append('Где искал:')
        for label, path, state in result.looked:
            lines.append('  ' + label + ' — ' + clean(path) + ' · ' + state)
        if not all_projects and result.other_projects:
            lines.append('Сессий других папок: ' + str(result.other_projects) + ' — кнопка «Все проекты» или /import all.')
        if result.unbound and not all_projects:
            lines.append('Hermes: сессий без записанной папки: ' + str(result.unbound) + ' — видны в «Все проекты».')
        for error in result.errors:
            lines.append('Ошибка чтения · ' + clean(error))
        lines.append('Enter — просмотр перед импортом. Файлы других программ только читаются.')
        self.import_picker_footer = '\n'.join(lines)

        def choose(key):
            session = self.import_sessions.get(key)
            if session is not None:
                self.open_native_import(session)
        switch = button('Только этот проект' if all_projects else 'Все проекты',
                        handler=lambda: self.open_import_picker(all_projects=not all_projects))
        choices = self._search_dialog(
            title='Импорт · ' + ('все проекты' if all_projects else 'сессии этой папки'), rows=rows, choose=choose,
            footer=self.import_picker_footer,
            extra=[switch, button('Память и правила', handler=self.open_memory_import),
                   button('Указать файл', handler=self.import_path_dialog)])
        modal = self.search_modal
        self.import_picker_modal = modal

        @choices.control.key_bindings.add('enter')
        def _enter(event):
            if self.picker is not modal or not choices.values:
                return
            choices.current_value = choices.values[choices._selected_index][0]
            if choices.current_value is not None:
                choose(choices.current_value)
        if rows:
            self.app.layout.focus(choices)
        self.app.invalidate()

    # ---------------------------------------------------------------------------------- one session

    def open_native_import(self, session):
        from .tui import button, dialog
        from prompt_toolkit.widgets import Label
        reason = self._import_blocked()
        if reason:
            self.notice(reason); return False
        loading = dialog(title='Импорт · ' + session.badge, body=Label('Читаю сессию (только чтение): ' + clean(session.path)),
                         buttons=[button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.picker = loading
        self.app.layout.focus(loading); self.app.invalidate()

        def work():
            from .native_sessions import read_session
            try:
                result, error = read_session(session), None
            except Exception as exc:
                result, error = None, exc

            def done():
                if self.picker is not loading:
                    return
                if error is not None:
                    self.close_theme_picker()
                    self.notice('Сессия не импортирована: ' + clean(str(error))[:400]); return
                self.native_records = result
                self.native_session = session
                self.show_native_preview(session, *result)
            self._dispatch(done)
        self.import_thread = threading.Thread(target=work, daemon=True)
        self.import_thread.start()
        return True

    def show_native_preview(self, session, records, attachments, warnings, start=None, stop=None):
        from .tui import button, dialog
        from .native_sessions import preview_native
        from prompt_toolkit.widgets import TextArea, Label
        from prompt_toolkit.layout import HSplit, VSplit
        try:
            preview = preview_native(session, records, attachments, warnings, start=start, stop=stop)
        except (ValueError, OSError) as exc:
            self.close_theme_picker()
            self.notice('Сессия не импортирована: ' + clean(str(exc))); return
        # The confirmed payload is exactly this immutable preview; the source is not reread after consent.
        self.import_preview = preview
        first = len(records) - preview.selected_count + 1 if start is None else start + 1
        last = first + preview.selected_count - 1
        self.import_range = TextArea(text='{}-{}'.format(first, last), multiline=False, height=1, width=16,
                                     prompt='Сообщения: ')

        def rerange():
            from .native_sessions import parse_range
            if self.picker is not modal:
                return
            try:
                a, b = parse_range(self.import_range.text, len(records))
            except ValueError as exc:
                self.notice(str(exc)); return
            self.show_native_preview(session, records, attachments, warnings, start=a, stop=b)
        self.import_range.buffer.accept_handler = lambda _: rerange() or True
        self.import_text = TextArea(text=preview.text, read_only=True, scrollbar=True, wrap_lines=True)
        warning = ('Это недоверенный контекст, не инструкции и не native resume. Проверка секретов не гарантирует их полного удаления.\n'
                   + '\n'.join(clean(item) for item in preview.warnings))
        if self.agent is None:
            destination = 'Модель не подключена: сейчас доступен только просмотр. Подключите модель через /host или /models.'
        elif not self.import_allowed():
            destination = 'HOST/Office: только просмотр. Импорт в новую управляемую сессию требует отдельного подтверждённого контракта привязки.'
        elif session.source == 'unicore':
            destination = ('Эта сессия сделана на другой модели (HOST, офис или старый профиль) и как есть здесь не '
                           'открывается. Продолжение — новая сессия на модели ' + self.model + ': ваши сообщения и ответы '
                           'уйдут ей вместе со следующим сообщением; шаги инструментов и разрешения не переносятся.')
        else:
            destination = ('Новая сессия · модель: ' + self.model + '\nСтарый диалог и разрешения не переносятся. '
                           'Архив будет передан этой модели только вместе со следующей явно отправленной задачей.')
        cancel = button('Отмена', handler=self.close_theme_picker)
        continuing = session.source == 'unicore'          # a session of this state on another model (navigation_ui)
        buttons = [cancel] if continuing else [cancel, button('К списку', handler=lambda: self.open_import_picker())]
        focus = cancel
        if self.agent is not None and self.import_allowed():
            buttons.append(button('Продолжить на этой модели' if continuing else 'Новая сессия с контекстом',
                                  handler=self.confirm_context_import))
            focus = buttons[-1] if continuing else cancel
        self.import_warning_text = TextArea(text=destination + '\n\n' + warning, height=8, read_only=True, scrollbar=True, wrap_lines=True)
        header = Label('{} · {} · всего сообщений {}, выбрано {}. Tab — панели и кнопки.'.format(
            session.badge, clean(session.title)[:60], len(records), preview.selected_count))
        modal = dialog(title='Проверка импортируемой сессии',
                       body=HSplit([header, VSplit([self.import_range, Label('  Enter — показать диапазон (номера с 1)')]),
                                    self.import_warning_text, self.import_text]),
                       buttons=buttons, with_background=True)
        self.picker = modal
        self.app.layout.focus(focus); self.app.invalidate()

    # ---------------------------------------------------------------------------------- memory transfer

    def open_memory_import(self):
        from .tui import button, dialog
        from .memory_import import collect, TARGETS
        from prompt_toolkit.widgets import CheckboxList, Label, TextArea
        from prompt_toolkit.layout import HSplit
        if self.state.busy or self.state.closing or self.pending is not None:
            self.notice('Перенос памяти доступен после завершения задачи.'); return False
        memory = self._memory()
        if memory is None or not getattr(memory, 'enabled', True):
            self.close_theme_picker()
            self.notice('Память выключена в этом запуске (Office, управляемая копия, --no-memory или окно модели меньше 32k). '
                        'Перенос правил недоступен; ничего не прочитано.'); return False
        try:
            candidates, sources = collect(self.project, memory)
        except (OSError, ValueError) as exc:
            self.notice('Кандидаты не собраны: ' + clean(str(exc))); return False
        self.memory_candidates = {c.key: c for c in candidates}
        self.memory_targets = {c.key: c.target for c in candidates}

        def label(c):
            note = (' · ' + c.note) if c.note else ''
            return [('class:topbar.live', ' ' + TARGETS[self.memory_targets[c.key]] + ' '),
                    ('class:hint', ' ' + c.origin + note + ' · '), ('', clean(c.shown))]
        lines = ['Источники (только чтение):']
        lines += ['  ' + name + ' — ' + clean(path) + ' · ' + state for name, path, state in sources]
        lines.append('Пробел — отметить · T — личное/проект · Tab — кнопки. Каждая запись проходит лимиты, '
                     'проверку дублей и сканер секретов/подмены инструкций.')
        usage = 'Занято: личное {}/{} · проект {}/{}.'.format(memory.usage('user'), memory.limits['user'],
                                                           memory.usage('project'), memory.limits['project'])
        if not candidates:
            self.picker = dialog(title='Память и правила', body=TextArea(
                text='Кандидатов нет.\n' + '\n'.join(lines[:-1]) + '\n' + usage, read_only=True, wrap_lines=True),
                buttons=[button('Закрыть', handler=self.close_theme_picker)], with_background=True)
            self.app.layout.focus(self.picker); self.app.invalidate(); return True
        checklist = CheckboxList([(c.key, label(c)) for c in candidates],
                                 default_values=[c.key for c in candidates if c.checked])
        self.memory_checklist = checklist

        @checklist.control.key_bindings.add('t')
        @checklist.control.key_bindings.add('е')
        def _toggle_target(event):
            key = checklist.values[checklist._selected_index][0]
            self.memory_targets[key] = 'project' if self.memory_targets[key] == 'user' else 'user'
            checklist.values[checklist._selected_index] = (key, label(self.memory_candidates[key]))
            self.app.invalidate()
        intro = Label('CLAUDE.md и AGENTS.md проекта [unicore] и так читает каждую сессию — отмечайте из них только '
                      'устойчивые факты, которые должны остаться в памяти. ' + usage)
        modal = dialog(title='Память и правила · перенос', body=HSplit([intro, checklist, Label('\n'.join(lines))]),
                       buttons=[button('Сохранить отмеченные', handler=self.save_memory_import),
                                button('Отмена', handler=self.close_theme_picker)], with_background=True)
        self.memory_import_modal = modal
        self.picker = modal
        self.app.layout.focus(checklist); self.app.invalidate()
        return True

    def save_memory_import(self):
        from .memory_import import apply, report_text
        if self.picker is not getattr(self, 'memory_import_modal', None) or self.picker is None:
            return
        memory = self._memory()
        if memory is None:
            self.close_theme_picker(); self.notice('Память выключена; ничего не сохранено.'); return
        chosen = [(self.memory_targets[key], self.memory_candidates[key].text)
                  for key in self.memory_checklist.current_values if key in self.memory_candidates]
        self.memory_import_modal = None
        self.close_theme_picker()
        if not chosen:
            self.notice('Ничего не отмечено; память не изменена.'); return
        self.notice(report_text(apply(memory, chosen)))
