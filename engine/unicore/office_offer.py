"""The agent proposes the office; the person decides.

The model already has recommend_execution_mode (execution_policy.py). When it recommends "multi" during a
task, the turn ends normally and this dialog asks the person right away: switch to the office and let the
executors continue the same task, or keep one agent. The mode changes only through the reviewed /mode path
after the turn is complete; nothing here starts executors or resources by itself.
"""
import subprocess

from .terminal_ui import clean

CONTINUE_OFFICE = ('Workflow включён. Продолжай исходную задачу с исполнителями. Раздай независимые части и проверь '
                   'результаты. Применяй проверенные изменения через integrate_child, если это требуется исходной '
                   'задачей и разрешена запись. При отказе остановись и сообщи причину.')
CONTINUE_SINGLE = 'Без Workflow: выполни эту задачу сам, одним агентом.'
CONTINUE_ULTRA = ('Pro включён: дальше ты сам решаешь, когда звать исполнителей. Продолжай исходную задачу; '
                  'если задачи не было, спроси, что сделать.')
# What the dialogue shows instead of the text above (the model still receives that text).
SHOWN_OFFICE = 'Workflow включён — задача передана исполнителям'
SHOWN_SINGLE = 'Без Workflow — задачу продолжает один агент'
SHOWN_ULTRA = 'Pro включён — агент сам решает, когда звать исполнителей'


class OfficeOfferMixin:
    def _office_seen(self, kind, payload):
        """Follow recommend_execution_mode calls of the main agent within the current task."""
        if payload.get('name') != 'recommend_execution_mode' or payload.get('session_id'):
            return
        if kind == 'tool_intent':
            arguments = payload.get('arguments') if isinstance(payload.get('arguments'), dict) else {}
            self._office_call = (payload.get('id'), arguments.get('target'), clean(str(arguments.get('reason', '')))[:500])
        elif kind == 'tool_result':
            call = getattr(self, '_office_call', None)
            ok = '"ok": true' in str(payload.get('result', '')).replace('"ok":true', '"ok": true')
            if call is not None and call[0] == payload.get('id') and ok:
                self._office_offer = {'target': call[1], 'reason': call[2]} if call[1] == 'multi' else None
            self._office_call = None

    def office_offer_pending(self):
        offer = getattr(self, '_office_offer', None)
        modes = getattr(self, 'modes', None)
        return bool(offer and modes is not None and getattr(modes, 'available', False) and modes.mode == 'single')

    def _office_has_commit(self):
        """The coordinator needs a worktree root and an existing commit. Leave the index untouched."""
        from .working_snapshot import SnapshotError, git
        try:
            result = git(self.project, 'rev-parse', '--is-inside-work-tree', '--show-prefix', '--verify', 'HEAD^{commit}')
        except (OSError, ValueError, SnapshotError, subprocess.SubprocessError):
            return False
        return result.startswith(b'true\n\n')  # an empty --show-prefix identifies the worktree root

    def open_office_offer(self):
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.widgets import Label
        from .tui import button, dialog
        offer = getattr(self, '_office_offer', None) or {}
        available = self._office_has_commit()
        lines = ['Агент предлагает раздать эту задачу исполнителям.', '',
                 'Почему: ' + (offer.get('reason') or 'задача делится на независимые части.'), '',
                 'Каждый исполнитель получает отдельную копию проекта. Незакоммиченные правки входят в '
                 'снимок, когда их можно проверить. Основной агент проверяет патч перед применением. '
                 'Для применения нужно разрешение на запись. При конфликте или неподдерживаемых атрибутах '
                 'интеграция останавливается.']
        buttons = []
        if available:
            buttons.append(button('Включить Workflow', handler=self.accept_office_offer))
            buttons.append(button('Всегда сам', handler=lambda: self.accept_office_offer(ultra=True)))
        else:
            lines += ['', 'Для Workflow откройте корневую папку Git-проекта с первым коммитом. '
                          'Сейчас можно продолжить одним агентом.']
        buttons += [button('Одним агентом', handler=self.decline_office_offer), button('Отмена', handler=self.close_theme_picker)]
        keys = 'Y — включить · A — всегда сам · ' if available else ''
        lines += ['', keys + 'N — одним агентом · Esc — ничего не отправлять']
        import textwrap
        width = max(30, min(80, self.app.output.get_size().columns - 8))
        text = '\n'.join(textwrap.fill(line, width, break_on_hyphens=False, subsequent_indent='   ' if line.startswith('   ') else '')
                         if line else '' for line in lines)
        self.picker = dialog(title='Режим Workflow', body=HSplit([Label(text)]), buttons=buttons,
                             with_background=False, preferred_width=84)
        self._office_dialog = self.picker
        self._office_available = available
        self.app.layout.focus(buttons[0])
        self.app.invalidate()

    def accept_office_offer(self, ultra=False):
        """Y: the office for this task. A ("always by itself"): ultra, the agent decides per task from now on."""
        if not getattr(self, '_office_available', False):
            return
        self._office_offer = None
        self.close_theme_picker()
        target = 'ultra' if ultra else 'multi'
        try:
            self.modes.set_mode(target)
            self.ui.mode = self.modes.mode
            self.args.mode = target
        except ValueError as exc:
            self.notice('Workflow не включён: ' + clean(str(exc)))
            return
        from .ultra_lanes import mode_changed
        mode_changed(self, quiet=True)
        self._submit_shown_as = SHOWN_ULTRA if ultra else SHOWN_OFFICE
        announce = getattr(self, 'announce', None)
        if callable(announce) and not ultra:      # ultra announces itself in mode_changed
            announce('office', 'исполнители получают задачу')
        self.submit(CONTINUE_ULTRA if ultra else CONTINUE_OFFICE)

    def decline_office_offer(self):
        self._office_offer = None
        self.close_theme_picker()
        self._submit_shown_as = SHOWN_SINGLE
        self.submit(CONTINUE_SINGLE)
