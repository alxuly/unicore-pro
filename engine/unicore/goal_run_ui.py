"""One explicit goal task UI. The backend alone owns dispatch and verification."""
import threading
from .terminal_ui import clean

_LABELS={'none':'запусков нет','running':'выполнение','checking':'проверка снимка',
         'verified':'объявленная проверка снимка пройдена','stopped':'остановлено',
         'failed':'не выполнено','unknown':'исход неизвестен'}

class GoalRunUI:
    def goal_run_status(self):
        controller=getattr(self.terminal,'goal_run',None)
        if controller is None:
            return 'Ограниченный запуск недоступен в этом исполнителе.'
        value=controller.view()
        state=value.get('state','unknown');limits=value.get('limits',{})
        text='Запуск по цели: '+_LABELS.get(state,'исход неизвестен')
        if value.get('run_id'):
            text+='\nID: '+clean(value['run_id'])+' · ревизия цели '+str(value.get('goal_revision','?'))
            text+='\nРезервирования запросов: '+str(value.get('request_reservations',0))+'/'+str(limits.get('max_requests','?'))
            text+=' · инструменты: '+str(value.get('tools_started',0))+'/'+str(limits.get('max_tool_calls','?'))
            if value.get('repair_limit')==1 and all(k in value for k in ('checks_reserved','repairs_reserved','check_cycle','phase')):
                text+='\nИсправления: резерв '+str(value['repairs_reserved'])+'/1'
                text+=' · проверки: резерв '+str(value['checks_reserved'])+'/2'
                text+='\nФаза: '+clean({'execute':'выполнение','check':'проверка','repair':'исправление','finalize':'завершение'}.get(value['phase'],'неизвестна'))+' · попытка проверки '+str(value['check_cycle']+1)
            text+='\nПричина: '+clean(str(value.get('reason') or '—'))
            text+='\nНаблюдение владельца: '+clean(str(value.get('owner_observation','не подтверждён')))
            if state=='verified':
                text+='\nПройдена только объявленная проверка конкретного снимка, не вся цель и не будущие изменения.'
                receipt=value.get('receipt') or {}
                text+='\nСнимок: '+clean(str(receipt.get('project_fingerprint','не указан')))
                text+='\nКандидат проверки: '+clean(str(receipt.get('candidate_sha256','не указан')))
        return text

    def goal_run_command(self,arguments):
        if arguments in ('','status'):
            self.notice(self.agent.goal_command('/goal status'))
            self.notice(self.goal_run_status());return True
        if arguments=='stop':
            controller=getattr(self.terminal,'goal_run',None)
            if controller is None or not getattr(self,'_goal_worker_active',False):
                self.notice('Нет принадлежащего этому окну активного запуска по цели.');return False
            # Only this launch's observed event identifies its run. Persisted view
            # may still describe a previous finished run while worker is queued.
            value=getattr(self,'_goal_observed',None) or {}
            self.terminal.cancel_event.set()
            if not value.get('run_id'):
                self.terminal.cancel_event.set();self.answer(False)
                self.notice('Отмена запуска запрошена; начало и исход ещё не подтверждены.')
                return True
            result=controller.request_stop(value.get('run_id'))
            if result.get('accepted'):
                self.answer(False);self.notice('Остановка запрошена. Ожидаем завершения текущего вызова; откат не обещан.')
            else:self.notice('Остановка не подтверждена: '+clean(str(result.get('reason','владелец не подтверждён'))))
            return bool(result.get('accepted'))
        if arguments=='run':
            return self.preview_goal_run()
        if arguments.startswith('run ') or arguments.startswith('stop '):
            self.notice('Используйте /goal run или /goal stop без дополнительных аргументов.');return False
        self.notice(self.agent.goal_command('/goal '+arguments));return True

    def _goal_start_blocker(self):
        if self.state.busy or self.state.closing or self.pending is not None:
            return 'Сначала завершите работу и ответьте на подтверждение.'
        if self.pending_import is not None or getattr(self.args,'_pending_import',None) is not None or getattr(getattr(self.terminal,'office_context',None),'pending',None) is not None:
            return 'Сначала явно очистите ожидающий импорт. Контекст не переносится в запуск по цели.'
        return ''

    def preview_goal_run(self, *, repair_limit=0, limits=None, _expected_picker=None):
        from .goal_run import GoalRunLimits
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        reason=self._goal_start_blocker()
        if reason:self.notice(reason);return False
        controller=getattr(self.terminal,'goal_run',None)
        if controller is None:self.notice('Этот исполнитель не поддерживает ограниченный запуск.');return False
        if type(repair_limit) is not int or repair_limit not in (0,1):
            self.notice('Допустимо только 0 или 1 исправление.');return False
        if self.picker is not _expected_picker:return False
        if limits is None:limits=GoalRunLimits()
        if type(limits) is not GoalRunLimits:
            self.notice('Нужны четыре проверенных целочисленных ограничения.');return False
        preview=controller.prepare(limits,repair_limit=repair_limit)
        # prepare is read-only, but its validation callbacks may change UI scope.
        if self.picker is not _expected_picker:return False
        reason=self._goal_start_blocker()
        if reason:self.notice(reason);return False
        limits=preview.limits
        repair_text=('Автоматического исправления нет; максимум одна проверка.' if repair_limit==0 else
                     'Разрешается максимум одно автоматическое исправление после доказанного ненулевого завершения проверки; максимум две отдельные проверки. Отказ, отмена, неизвестный исход или изменение привязки не разрешают исправление.')
        text=('Одна явная задача по цели. '+repair_text+'\nОбщие бюджеты не сбрасываются. Обычные подтверждения инструментов сохраняются; каждая проверка требует отдельного Ask.\n\n'
              'Цель / ревизия '+str(preview.goal_revision)+':\n'+preview.goal_text+
              '\n\nПроект: '+preview.project+'\nСессия: '+preview.session_id+'\nМодель: '+self.model+
              '\nИсточник: '+clean(str(self.connection_info.get('source','не указан')))+
              '\nManual Single · Ask. Режим и разрешения не меняются.\n'
              'Шаги модели: '+str(limits.max_steps)+'; резервирования запросов: '+str(limits.max_requests)+
              '; инструменты: '+str(limits.max_tool_calls)+'; срок: '+str(limits.max_seconds)+' с.\n'
              'Действуют также более строгие существующие лимиты модели и контекста. Это не денежный лимит. Срок ограничивает дальнейшие запуски и запрашивает отмену, но не гарантирует завершение вызова.\n'
              'Проверка: '+preview.checker_identity_json+'\n'
              'План — утверждённый контракт выполнения, не декомпозиция модели.\n'
              +('SHA256 плана: '+preview.plan_sha256+'\n' if getattr(preview,'plan_sha256','') else '')
              +('Модели передаётся только недоверенное наблюдение: {"schema_version":1,"kind":"declared_check_failed","check_cycle":0,"exit_code":N}, N=1..255. Вывод, код и пути проверки не передаются.\n' if repair_limit else '')+
              'Полный код проверки будет отдельно предложен для подтверждения. Запуск задачи не разрешает выполнение проверки.\n'+preview.disclosure+
              '\n\nТочный запрос задачи:\n'+preview.task)
        content=TextArea(text=clean(text),read_only=True,scrollbar=True,wrap_lines=True)
        def confirm():
            if self.picker is not modal or self.pending is not None:return
            size=self.app.output.get_size()
            if size.columns<60 or size.rows<20 or content.window not in self.app.layout.visible_windows:
                self.notice('Для подтверждения нужен видимый просмотр минимум 60×20.');return
            reason=self._goal_start_blocker()
            if reason:self.notice(reason);return
            self.close_theme_picker()
            self.terminal.cancel_event.clear()
            self._goal_worker_active=True;self._goal_observed=None;self._goal_limits=preview.limits;self._goal_repair_notices=set();self._goal_repair_started=False;self._goal_plan_sha256=getattr(preview,'plan_sha256','')
            self.state.busy=True;self.state.streamed=False;self.state.turn_children.clear()
            self.worker=threading.Thread(target=self._goal_work,args=(controller,preview),name='unicore-goal-task',daemon=False)
            try:self.worker.start()
            except Exception:
                self.worker=None;self._goal_worker_active=False;self.state.busy=False
                self.notice('Не удалось запустить рабочий поток. Задача не началась; повтор не выполняется автоматически.')
            self.app.invalidate()
        def change_repair():
            if self.picker is not modal or self.pending is not None:return
            # Invalidate this dialog even if a fresh backend preview is refused.
            self.close_theme_picker()
            try:self.preview_goal_run(repair_limit=1-repair_limit,limits=limits)
            except Exception as exc:
                self.notice('Новый просмотр не подготовлен: '+clean(str(exc))+'. Запуск не выполнен.')
        def edit_budget():
            if self.picker is not modal or self.pending is not None:return
            reason=self._goal_start_blocker()
            if reason:self.notice(reason);return
            self.close_theme_picker()
            self._goal_budget_editor(limits,repair_limit)
        cancel=button('Отмена',handler=lambda:self.close_theme_picker() if self.picker is modal else None)
        modal=dialog(title='Запустить одну задачу по цели?',body=content,
                     buttons=[cancel,button('Запустить',handler=confirm),button('Исправления: '+str(repair_limit),handler=change_repair),button('Бюджет',handler=edit_budget)],with_background=True)
        self.goal_preview=preview;self.goal_preview_text=content;self.goal_confirmation=modal;self.goal_confirm=confirm;self.goal_preview_cancel=cancel;self.goal_change_repair=change_repair;self.goal_edit_budget=edit_budget
        self.picker=modal;self.app.layout.focus(cancel);self.app.invalidate();return True

    def _goal_budget_editor(self,limits,repair_limit):
        from .goal_run import GoalRunLimits
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea,Label
        from prompt_toolkit.layout import HSplit,VSplit
        names=(('max_steps','Шаги модели (1–16)'),('max_requests','Запросы (1–16)'),
               ('max_tool_calls','Инструменты (0–64)'),('max_seconds','Срок, секунды (10–600)'))
        fields={name:TextArea(text=str(getattr(limits,name)),multiline=False,height=1,width=12) for name,_ in names}
        error=Label(text='')
        def apply():
            if self.picker is not modal or self.pending is not None:return
            reason=self._goal_start_blocker()
            if reason:error.text=reason;self.app.invalidate();return
            values={}
            for name,_ in names:
                text=fields[name].text.strip()
                if not text or len(text)>3 or any(c not in '0123456789' for c in text):
                    error.text='Нужны целые числа ASCII (до 3 цифр); пустые поля не заменяются значениями по умолчанию.'
                    self.app.invalidate();return
                values[name]=int(text)
            try:
                selected=GoalRunLimits(**values)
            except ValueError:
                error.text='Проверьте диапазоны. Число шагов не должно превышать число запросов.'
                self.app.invalidate();return
            try:self.preview_goal_run(limits=selected,repair_limit=repair_limit,_expected_picker=modal)
            except Exception as exc:
                if self.picker is modal:self.close_theme_picker()
                self.notice('Новый просмотр не подготовлен: '+clean(str(exc))+'. Запуск не выполнен.')
        body=HSplit([
            Label(text='Только этот новый запуск. Общие бюджеты не сбрасываются при исправлении.'),
            *[VSplit([Label(text=label,width=30),fields[name]],padding=1) for name,label in names],
            Label(text='Срок запрашивает отмену, но не гарантирует время завершения. Шаги ≤ запросы.'),
            Label(text='Отмена закрывает подготовку запуска. Настройки не сохраняются.'),error])
        cancel=button('Отмена',handler=lambda:self.close_theme_picker() if self.picker is modal else None)
        modal=dialog(title='Бюджет нового запуска',body=body,buttons=[cancel,button('Просмотр',handler=apply)],with_background=True)
        self.goal_budget_fields=fields;self.goal_budget_dialog=modal;self.goal_budget_apply=apply;self.goal_budget_error=error;self.goal_budget_cancel=cancel
        self.picker=modal;self.app.layout.focus(cancel);self.app.invalidate()

    def _goal_work(self,controller,preview):
        result=None;error=None
        try:result=controller.start(preview)
        except BaseException as exc:error='Остановлено.' if isinstance(exc,KeyboardInterrupt) else clean(str(exc))
        self._dispatch(lambda:self._goal_finished(result,error))

    def _goal_finished(self,result,error):
        self._goal_worker_active=False;self._goal_observed=None
        self.state.busy=False;self.state.turn_children.clear()
        if error:self.notice('Запуск по цели не завершён: '+error+' Автоматического повтора нет.')
        elif result is not None:
            if result.response and not self.state.streamed:
                self.state.append(result.response);self._refresh_transcript()
            self.notice('Запуск по цели: '+_LABELS.get(result.state,'исход неизвестен')+' · '+clean(str(result.reason)))
            if result.state=='verified':self.notice('Пройдена объявленная проверка снимка. Это не доказательство всей цели или будущих изменений.')
        if self.state.closing:self.exit_with_draft(result=0)
        else:self.app.invalidate()

    def goal_repair_event(self,kind,payload):
        # A durable authorization is not proof that a provider was invoked.
        if not getattr(self,'_goal_worker_active',False):return
        current=getattr(self,'_goal_observed',None) or {}
        if not current.get('run_id') or payload.get('run_id')!=current['run_id']:return
        expected=getattr(self,'_goal_plan_sha256','')
        if not expected or payload.get('plan_sha256')!=expected:return
        if kind=='goal.run.repair_authorized':
            if type(payload.get('check_cycle')) is not int or payload['check_cycle']!=0 or payload.get('repair_index')!=1:return
            key=(current['run_id'],expected,0)
            seen=getattr(self,'_goal_repair_notices',set())
            if key in seen:return
            seen.add(key);self._goal_repair_notices=seen
            self._goal_repair_started=False
            self.notice('Разрешённое исправление 1/1 подготовлено; общий бюджет не сброшен. Ожидается следующий шаг. /goal stop — запросить остановку.')
        elif kind=='provider_start' and type(payload.get('check_cycle')) is int and payload['check_cycle']==1:
            self._goal_repair_started=True

    def goal_activity_visible(self):
        value=getattr(self,'_goal_observed',None)
        return bool(getattr(self,'_goal_worker_active',False) and self.state.busy and isinstance(value,dict) and value.get('state') in ('running','checking'))

    def goal_activity(self):
        value=getattr(self,'_goal_observed',None) or {}
        limits=getattr(self,'_goal_limits',None)
        phase='проверка' if value.get('state')=='checking' else 'работа'
        if value.get('phase')=='repair':
            phase='исправление' if getattr(self,'_goal_repair_started',False) else 'исправление подготовлено'
        elif value.get('phase')=='finalize':phase='завершение, результат ещё не подтверждён'
        if value.get('phase')=='check' and value.get('repair_limit')==1:
            phase='проверка '+str(value.get('check_cycle',0)+1)+'/2'
        text='Цель · '+phase+' · запросы '+str(value.get('request_reservations',0))+'/'+str(getattr(limits,'max_requests','?'))
        if self.app.output.get_size().columns>=80:
            text+=' · инструменты '+str(value.get('tools_started',0))+'/'+str(getattr(limits,'max_tool_calls','?'))
        return [('class:hint',text)]
