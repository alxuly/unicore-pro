"""TUI-only draft lifecycle; file text is never submitted automatically."""
import uuid
from .drafts import DraftStore,DraftError,ERROR,WARNING

class DraftMixin:
    def draft_office_same(self):
        from .office_drafts import OfficeDraftBinding
        binding=getattr(self,'draft_office_binding',None)
        return (type(binding) is OfficeDraftBinding
                and getattr(self.terminal,'office_draft_binding',None) is binding
                and getattr(self.args,'_managed_office_contract',None) is binding.contract
                and getattr(self.args,'_managed_layout',None)==binding.contract.layout
                and str(getattr(self.args,'office_config',''))==str(binding.contract.office_path)
                and self.config_path is not None and str(self.config_path)==str(binding.contract.profile_path)
                and self.agent.store is binding.store and self.session_id==binding.session_id
                and self.project==binding.project)
    def draft_start(self):
        from .engine import Agent
        self.draft_store=None;self.draft_timer=None;self.draft_generation=0;self.draft_conflict=False
        self._draft_warned=False
        self.draft_status='';self.draft_binding=(self.agent,self.project,self.session_id)
        self.draft_office_binding=getattr(self.terminal,'office_draft_binding',None)
        from . import platform_compat
        office=self.draft_office_same()
        if (type(self.agent) is not Agent or ((self.managed_session() or getattr(self.args,'_managed_layout',None) is not None) and not office)
                or getattr(self,'claude_selected',False)):
            return
        try:
            store=DraftStore(self.agent.store,self.session_id,self.project,**({'office_binding':self.draft_office_binding} if office else {}));self.draft_store=store
            self.draft_source_store=self.agent.store
            saved=store.data['editor'];pending=store.data['pending']
            # No questions at start (27.11, the owner: «без драфт и рековер»). What was typed comes back into the
            # input; a message that was being sent when the last run ended comes back too (it is also in the
            # history that /resume shows), and Enter sends it again. Nothing waits for /draft any more.
            if pending is not None:
                text=saved if saved.strip() else pending['text']
                if not self.editor.text and text.strip():
                    self.editor.text=text;self.editor.buffer.cursor_position=len(text)
                    self.notice('Прошлый запуск оборвался на этом сообщении. Оно снова в поле ввода: Enter — отправить ещё раз.'
                                if text==pending['text'] else 'Недописанный текст снова в поле ввода.')
                store.write(self.editor.text,None);saved=self.editor.text;pending=None
            elif saved and not self.editor.text:
                self.editor.text=saved;self.editor.buffer.cursor_position=len(saved);self.notice('Недописанный текст снова в поле ввода.')
            self.draft_status='Черновик: конфликт' if self.draft_conflict else 'Черновик: сохранён' if self.editor.text==saved else 'Черновик: ожидает сохранения'
            self.editor.buffer.on_text_changed+=self.draft_changed
            if self.editor.text!=saved and not self.draft_conflict:self.draft_changed(None)
        except Exception:
            if self.draft_store is not None:self.draft_store.close();self.draft_store=None
            self.notice('Черновик ввода не сохраняется на диск в этой сессии: набранный текст живёт только в этом окне.')
    def draft_same(self):
        return (getattr(self,'draft_binding',None)==(self.agent,self.project,self.session_id)
                and getattr(self,'draft_source_store',None) is getattr(self.agent,'store',None)
                and (self.draft_office_same() if getattr(self,'draft_office_binding',None) is not None
                     else not self.managed_session() and getattr(self.args,'_managed_layout',None) is None)
                and not getattr(self,'claude_selected',False))
    def draft_changed(self,event):
        self.draft_generation+=1
        if self.draft_timer is not None:self.draft_timer.cancel()
        self.draft_timer=None
        if self.draft_conflict:self.draft_status='Черновик: конфликт';return
        self.draft_status='Черновик: ожидает сохранения'      # saved half a second after the last key
        generation=self.draft_generation
        def save():
            self.draft_timer=None
            if generation==self.draft_generation:
                self.draft_flush()
                if hasattr(self,'app'):self.app.invalidate()     # an idle screen is not redrawn by itself
        if self.loop is not None:self.draft_timer=self.loop.call_later(.5,save)
    def draft_flush(self):
        store=getattr(self,'draft_store',None)
        if store is None:return True
        if self.draft_timer is not None:self.draft_timer.cancel();self.draft_timer=None
        try:
            if not self.draft_same() or self.draft_conflict:raise DraftError(ERROR)
            if store.data['editor']!=self.editor.text:store.write(self.editor.text,store.data['pending'])
            else:store.verify()
            self.draft_status='Черновик: сохранён';return True
        except Exception:
            # The automatic save is best-effort: the text is always in the input box. On a disk the antivirus keeps
            # locking, this fires on every keystroke batch, so warn ONCE and then only show it in the status line —
            # never a wall of «Черновик не сохранён» (26.11).
            self.draft_status='Черновик: не сохранён';self._draft_warn_once();return False
    def draft_before_submit(self,value):
        store=getattr(self,'draft_store',None)
        if store is None:return None
        if not self.draft_same():return None      # the saved copy belongs to another session: send without the marker
        self.draft_conflict=False                 # a message is never held back for /draft (27.11)
        nonce=uuid.uuid4().hex
        try:
            # Persist original editor text, never the composite import/request.
            store.write('',{'id':nonce,'text':value})
        except Exception:
            # The draft file could not be written (antivirus, locked disk). Don't block the person's task over a
            # best-effort marker — send it, just without the "possibly sent" tracking. Warn once.
            self._draft_warn_once();return None
        self.draft_status='Черновик: задача ожидает подтверждённого завершения'
        return nonce
    def draft_work_finished(self,nonce,success,stopped=False):
        # stopped: the person pressed Ctrl-C and saw the task stop. The text is not kept as "possibly sent":
        # their next message is a new decision, not a retry. Unknown ACTIONS stay in the journal (/recover).
        store=getattr(self,'draft_store',None)
        if store is None or nonce is None:return
        try:
            if not self.draft_same():raise DraftError(ERROR)
            pending=store.data['pending']
            if pending is None or pending['id']!=nonce:return
            # Failure is intentionally ambiguous. Never label it definitely unsent.
            if success or stopped:store.write(self.editor.text,None)
            else:store.write(self.editor.text,pending)
            self.draft_status='Черновик: сохранён'
            # A failed model request gets its own recovery card; do not stack a second warning on it.
            if not success and not stopped and not getattr(self,'_provider_card_next',False):self.notice('Исход сохранённой задачи не установлен. /draft — просмотр; не повторяйте без сверки истории.')
        except Exception:self.draft_status='Черновик: не сохранён';self._draft_warn_once()
    def _draft_warn_once(self):
        """Say once per session that the draft can't be written to disk; after that the status line is enough."""
        if getattr(self,'_draft_warned',False):return
        self._draft_warned=True
        self.notice('Черновик не удаётся сохранять на диск (возможно, мешает антивирус). Набранный текст остаётся '
                    'в этом окне. Это предупреждение больше не повторится.')
    def open_draft(self):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        store=getattr(self,'draft_store',None)
        if store is None or self.state.busy or self.state.closing or self.pending is not None or self.picker is not None:
            self.notice('Просмотр сохранённого черновика недоступен.');return False
        if not self.draft_same():self.notice(ERROR);return False
        pending=store.data['pending'];saved=pending['text'] if pending else store.data['editor'];revision=store.data['revision']
        warning=( 'Возможно, задача уже отправлена или выполнена. Сначала сверьте историю. Восстановление НЕ разрешает повтор внешних действий.\n' if pending else 'Сохранённая локальная копия; восстановление не отправляет её модели.\n')
        warning+=WARNING+'\nTab: поля; PgUp/PgDn: прокрутка. «Убрать копию» не отменяет выполненных действий.\n\n'
        text=TextArea(text=warning+saved,read_only=True,scrollbar=True,wrap_lines=True)
        def valid():
            size=self.app.output.get_size()
            return (self.picker is panel and self.draft_same() and not self.state.busy and not self.state.closing
                    and self.pending is None and store.data['revision']==revision and size.columns>=40 and size.rows>=12
                    and all(w.window in self.app.layout.visible_windows for w in (text,restore_button,forget_button)))
        def restore():
            if not valid():
                self.notice('Состояние изменилось; восстановление не выполнено. Откройте /draft заново.');return
            if self.editor.text==saved:
                self.close_theme_picker();self.notice('Этот текст уже в поле ввода.');return
            if self.editor.text:
                self.notice('В поле уже есть другой текст — сначала очистите поле, затем «Восстановить» '
                            '(чтобы не потерять набранное).');return
            self.editor.text=saved;self.draft_conflict=False
            try:store.write(saved,None)
            except Exception:pass          # the text is already в поле; a failed re-save must not undo that
            self.close_theme_picker();self.draft_status='Черновик: сохранён';self.notice('Черновик возвращён в поле ввода.')
        def forget():
            # «Убрать копию» just deletes the saved file (robust, never the fragile re-write) and leaves the typed
            # text in the field. It always unsticks the dialog, even if the file can't be removed.
            try:store.clear()
            except Exception:pass
            self.draft_conflict=False;self.draft_status='';self.close_theme_picker()
            self.notice('Локальная копия убрана.')
        cancel=button('Отмена',handler=self.close_theme_picker)
        restore_button=button('Восстановить в пустой ввод',handler=restore);forget_button=button('Убрать копию',handler=forget)
        panel=dialog(title='Локальная копия: не запуск',body=text,buttons=[cancel,restore_button,forget_button],with_background=True)
        self.draft_preview=text;self.draft_restore=restore;self.draft_forget=forget;self.picker=panel
        self.app.layout.focus(cancel);self.app.invalidate();return True
    def exit_with_draft(self,*,result=0):
        if self.draft_flush():self.app.exit(result=result);return True
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        binding=(self.agent,self.project,self.session_id)
        def cancel():
            if self.picker is not panel:return
            if isinstance(result,dict) and 'navigation' in result:
                request=result['navigation'];request.close()
                if getattr(self.args,'_prepared_navigation',None) is request:self.args._prepared_navigation=None
            self.draft_exit_cancel=None;self.state.closing=False;self.close_theme_picker()
        def leave():
            size=self.app.output.get_size()
            if (self.picker is panel and binding==(self.agent,self.project,self.session_id) and self.pending is None
                    and size.columns>=40 and size.rows>=12 and message.window in self.app.layout.visible_windows
                    and leave_button.window in self.app.layout.visible_windows):self.app.exit(result=result)
        cancel_button=button('Остаться',handler=cancel)
        message=TextArea(text='Запись не подтверждена. Tab: поля; PgUp/PgDn: прокрутка. Остаться и сохранить ввод или явно продолжить переход/выход без сохранения последних изменений? На диске может остаться старая копия.',read_only=True,scrollbar=True,wrap_lines=True)
        leave_button=button('Продолжить без сохранения',handler=leave)
        panel=dialog(title='Черновик не сохранён',body=message,buttons=[cancel_button,leave_button],with_background=True)
        self.draft_exit_cancel=(panel,cancel)
        self.picker=panel;self.app.layout.focus(cancel_button);self.app.invalidate();return False
    def draft_close(self):
        timer=getattr(self,'draft_timer',None)
        if timer is not None:timer.cancel()
        store=getattr(self,'draft_store',None)
        if store is not None:
            # Best effort only for abnormal exits; normal exits use explicit flush/choice.
            self.draft_flush();store.close();self.draft_store=None
