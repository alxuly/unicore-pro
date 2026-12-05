"""Experimental Claude panel; live selection is a sticky blocked mode, not a provider."""
import json
import threading
import time
from pathlib import Path
from .terminal_ui import clean

class ClaudeExperimentalUI:
    def claude_parent(self):
        from .claude_experimental import check_parent
        from .cli import default_paths
        return check_parent(self.terminal.ui.state_dir or default_paths()[1])

    def show_claude(self):
        if self.state.busy or self.pending is not None or self.state.closing:
            self.notice('Дождитесь остановки текущей работы.'); return
        from .claude_experimental import status_text
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea
        selected = getattr(self, 'claude_selected', False)
        text = status_text(self.claude_parent())
        text += ('\n\nClaude выбран: обычные задачи заблокированы, fallback отсутствует.' if selected else
                 '\n\nПросмотр панели не меняет текущую модель. Выбор Claude блокирует обычные задачи до явного возврата.')
        self.claude_check_button = button('OFFLINE runtime-проверка', handler=self.start_claude_check)
        if getattr(self, 'claude_last_check', None) is not None:
            outcome = (getattr(self, 'claude_last_result', None) or {}).get('kind', 'ошибка')
            text += '\nПоследняя offline-проверка: ' + clean(str(outcome)) + ' · ' + time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.claude_last_check)) + ' (не статус подписки).'
        actions = [button('Выбрать Claude', handler=self.select_claude),
                   self.claude_check_button,
                   button('OFFLINE + копия выбранных файлов', handler=self.start_claude_copy_check),
                   button('Как войти', handler=self.claude_login_plan)]
        if selected:
            actions.append(button('Вернуться к модели', handler=self.restore_claude_route))
        actions.append(button('Закрыть', handler=self.close_theme_picker))
        self.picker = dialog(title='Claude Code · экспериментально · LIVE OFF',
                             body=TextArea(text=text, read_only=True, scrollbar=True, wrap_lines=True),
                             buttons=actions, stack_buttons=True, with_background=True)
        self.app.layout.focus(self.picker); self.app.invalidate()

    def select_claude(self):
        if self.state.busy or self.pending is not None or self.state.closing: return
        self.claude_selected = True
        self.close_theme_picker()
        self.notice('Выбран Claude experimental. Live выключен; запросы не отправляются ни Claude, ни прежней модели. Черновик и профиль сохранены. /claude — явный возврат.')

    def restore_claude_route(self):
        if self.state.busy or self.pending is not None or self.state.closing: return
        self.claude_selected = False
        self.close_theme_picker()
        self.notice('Явный возврат к прежней модели/профилю. Ничего не отправлено; черновик сохранён.')

    def claude_login_plan(self):
        from .claude_experimental import LOGIN_PLAN
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea
        self.picker = dialog(title='Вход в подписку · только инструкция',
                             body=TextArea(text=LOGIN_PLAN, read_only=True, scrollbar=True, wrap_lines=True),
                             buttons=[button('Назад', handler=self.show_claude)], with_background=True)
        self.app.layout.focus(self.picker); self.app.invalidate()

    def start_claude_copy_check(self):
        self.start_claude_check(working_copy=True)

    def start_claude_check(self, *, working_copy=False):
        from .claude_experimental import local_status
        if self.state.busy or self.pending is not None or self.state.closing: return
        if getattr(self, 'claude_cleanup_blocked', False):
            self.notice('Очистка прошлого offline runtime не подтверждена. Новый запуск запрещён; нужна проверка оператором.'); return
        parent = self.claude_parent()
        try:
            project, resolved_parent = Path(self.project).resolve(), parent.resolve()
        except (OSError, RuntimeError, ValueError):
            self.notice('Не удалось проверить границу проекта. Ничего не запущено.'); return
        if resolved_parent == project or project in resolved_parent.parents:
            self.notice('Каталог offline-проверки должен быть вне текущего проекта. Ничего не запущено.'); return
        if local_status(parent).get('availability') == 'unavailable':
            self.notice('Проверенный offline runtime недоступен. Ничего не запущено; fallback отсутствует.'); return
        self.close_theme_picker()
        self.terminal.cancel_event.clear()
        self.state.busy = True
        self.notice('OFFLINE Claude: запрошен Manual (default); только синтетический проект и собственный TLS endpoint. Пустой тестовый auth-профиль сохраняется. Не подписка и не живая модель. Каждое действие требует подтверждения.')
        self._claude_generation = getattr(self, '_claude_generation', 0) + 1
        self.worker = threading.Thread(target=self._claude_work, args=(self._claude_generation, working_copy), name='unicore-claude-offline-ui', daemon=False)
        try:
            self.worker.start()
        except BaseException:
            self.terminal.cancel_event.set()
            self.claude_cleanup_blocked = True
            self.notice('Запуск UI worker не подтверждён. Новый offline-запуск заблокирован; ожидается завершение, если поток стартовал.')
            if self.worker.ident is None:
                self.state.busy = False
                self.worker = None  # Unstarted Python thread cannot be joined.
            # A started thread, even already finished, owns busy until its callback.

    def _claude_work(self, generation, working_copy=False):
        from .claude_experimental import run_check, CleanupUncertain
        result = error = None; blocked = False
        try:
            def emit(kind, data):
                text = 'OFFLINE Claude · ' + clean(kind)
                if kind == 'permission_mode':
                    text += ' · Manual (default) подтверждён native'
                if kind == 'phase': text += ' · ' + clean(str(data.get('phase', data.get('name', ''))))
                self._dispatch(lambda text=text: self.notice(text))
            result = run_check(self.claude_parent(), self.terminal.cancel_event, self.approve, emit,
                               **({"working_copy": True} if working_copy else {}))
        except BaseException as exc:
            blocked = isinstance(exc, CleanupUncertain)
            error = clean(str(exc)) or 'Offline-проверка остановлена.'
        self._dispatch(lambda: self._claude_finished(result, error, blocked, generation))

    def _claude_finished(self, result, error, blocked, generation=None):
        if generation is not None and generation != getattr(self, "_claude_generation", None):
            return
        self.claude_last_result, self.claude_last_error = result, error
        self.claude_last_check = time.time()
        self.state.busy = False
        self.claude_cleanup_blocked = blocked
        if error:
            self.notice('OFFLINE Claude: ' + error)
        elif result:
            self.notice('OFFLINE Claude · ' + result['kind'] + '\n' +
                        clean(json.dumps(result['data'], ensure_ascii=True)) +
                        '\nЭто результат локальной проверки, не авторизация и не live-приёмка. Оригинальный проект не затронут.')
        if self.state.closing:
            self.exit_with_draft(result=1 if blocked else 0)
        else:
            self.app.invalidate()
