"""Explicit private editor copies, never a task queue or prompt source."""
ERROR='Полка недоступна или изменилась. Закройте окно и проверьте /drafts; автоматического повторения нет.'
WARNING=('Это отдельные локальные plaintext-копии только текста ввода этой сессии. Они могут содержать секреты. '
         'История, ожидающие imports/@ и неизвестная отправка не копируются как отдельные источники. '
         'Сохранить не очищает ввод. Загрузить только в пустой ввод, без отправки; копия остаётся. '
         'Удаление не стирает текущий ввод, историю, backups или возможные остатки; secure erase не обещается. '
         'Это не очередь и не steering. Tab: поля, PgUp/PgDn: текст.')

class ShelfUI:
    def open_shelf(self):
        from .draft_shelf import Shelf,bounded_sqlite
        from .drafts import DraftStore
        from .engine import Agent
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea,RadioList
        from prompt_toolkit.layout import HSplit
        ds=getattr(self,'draft_store',None)
        def available():
            return (type(ds) is DraftStore and type(self.agent) is Agent and getattr(self,'draft_store',None) is ds
                    and self.draft_same() and not self.draft_conflict and ds.data['pending'] is None
                    and ds.office_binding is None and not self.state.busy and not self.state.closing
                    and self.pending is None and not self.managed_session()
                    and not getattr(self.args,'_managed_layout',None) and not getattr(self.agent,'_managed_layout',None)
                    and not getattr(self,'claude_selected',False) and not getattr(self,'external_editor_running',False))
        if self.picker is not None or not available():self.notice(ERROR);return False
        original=self.editor.text
        guard=ds.guard;db_lock=ds.store._lock
        if not guard.acquire(False):self.notice(ERROR);return False
        acquired=False
        try:
            acquired=db_lock.acquire(False)
            if not acquired:self.notice(ERROR);return False
            with bounded_sqlite(ds.store._db):
                if not self.draft_flush() or not available() or self.editor.text!=original or ds.data['editor']!=original:self.notice(ERROR);return False
        except Exception:self.notice(ERROR);return False
        finally:
            if acquired:db_lock.release()
            guard.release()
        actor=self.agent
        captured=(actor,actor.store,self.session_id,self.project,self.model,self.config_path,actor.provider,
                  self.draft_generation,ds.data['revision'],self.pending_import,getattr(self.args,'_pending_import',None),
                  getattr(getattr(self.terminal,'office_context',None),'pending',None),getattr(self,'pending_file_attachment',None))
        def same(revision=None):
            try:
                expected=captured if revision is None else captured[:8]+(revision,)+captured[9:]
                current=(self.agent,self.agent.store,self.session_id,self.project,self.model,self.config_path,self.agent.provider,
                         self.draft_generation,ds.data['revision'],self.pending_import,getattr(self.args,'_pending_import',None),
                         getattr(getattr(self.terminal,'office_context',None),'pending',None),getattr(self,'pending_file_attachment',None))
                return available() and ds.guard is guard and ds.store is captured[1] and ds.store._lock is db_lock and self.editor.text==original and all((a is b if i in (0,1,6,9,10,11,12) else a==b) for i,(a,b) in enumerate(zip(expected,current)))
            except Exception:return False
        try:shelf=Shelf(ds);snapshot=shelf.view()
        except Exception:self.notice(ERROR);return False
        if self.picker is not None or not same():self.notice(ERROR);return False
        def visible(*widgets):
            size=self.app.output.get_size()
            return size.columns>=60 and size.rows>=20 and all(w.window in self.app.layout.visible_windows for w in widgets)
        def publish(panel,focus):self.picker=panel;self.app.layout.focus(focus);self.app.invalidate()
        def quarantine(panel):
            if getattr(self,'draft_store',None) is ds:self.draft_conflict=True;self.draft_status='Черновик: конфликт'
            if self.picker is panel:self.close_theme_picker()
            self.notice('Возможно, новая копия уже записана в исходный черновик. Автозамена остановлена; проверьте /draft. Полка не удалена.')
        def review(kind,entry=None):
            if self.picker is not listing or not same():self.notice(ERROR);return
            if kind=='load' and original:self.notice('Загрузка только в пустой ввод. Сначала явно сохраните или очистите текущий текст.');return
            if kind=='save' and not original:self.notice('Пустой ввод не сохраняется на полку.');return
            text=original if kind=='save' else entry.text
            body=TextArea(text=text,read_only=True,wrap_lines=True,scrollbar=True)
            note=TextArea(text=WARNING+'\nДействие: '+{'save':'сохранить отдельную копию','load':'загрузить в пустой ввод, не отправлять','delete':'удалить только эту копию с полки'}[kind],read_only=True,wrap_lines=True,scrollbar=True,height=6)
            claimed=False
            def commit():
                nonlocal claimed
                if claimed or self.picker is not panel or not same() or not visible(note,body,action):self.notice(ERROR);return False
                gate=actor._autonomy_gate
                if not gate.acquire(False):self.notice(ERROR);return False
                attempted_load=False;locked=False;db_locked=False
                try:
                    locked=guard.acquire(False)
                    if not locked:raise ValueError()
                    db_locked=db_lock.acquire(False)
                    if not db_locked:raise ValueError()
                    with bounded_sqlite(captured[1]._db):
                        if not same():raise ValueError()
                        shelf.verify(snapshot)
                        if not same():raise ValueError()
                        claimed=True
                        if kind=='save':shelf.save(original,snapshot)
                        elif kind=='delete':shelf.delete(entry.id,snapshot)
                        else:
                            if original or self.editor.text:raise ValueError()
                            attempted_load=True;ds.write(entry.text,None)
                            if self.picker is not panel or not same(captured[8]+1) or ds.data['editor']!=entry.text:
                                quarantine(panel);return False
                            # Any failure after durable write must block stale empty autosave.
                            self.editor.text=entry.text
                            self.draft_status='Черновик: сохранён'
                        if self.picker is panel:self.close_theme_picker()
                        self.notice({'save':'Копия сохранена на полке; ввод оставлен.','load':'Копия загружена как ввод. Отправка только отдельным Enter; полка сохранена.','delete':'Копия удалена с полки; текущий ввод не изменён.'}[kind]);return True
                except Exception:
                    if attempted_load:quarantine(panel)
                    else:
                        if self.picker is panel:self.close_theme_picker()
                        self.notice('Результат записи полки не подтверждён. Откройте /drafts заново для сверки; ввод не очищен.')
                    return False
                finally:
                    if db_locked:db_lock.release()
                    if locked:guard.release()
                    gate.release()
            cancel=button('Отмена',handler=self.close_theme_picker);action=button({'save':'Сохранить копию','load':'Загрузить ввод','delete':'Удалить копию'}[kind],handler=commit)
            panel=dialog(title='Полка: явное действие, не отправка',body=HSplit([note,body]),buttons=[cancel,action],with_background=True)
            self.shelf_preview=body;self.shelf_commit=commit;publish(panel,cancel)
        values=[(entry.id,str(i+1)+'. '+entry.created_at+' · '+str(len(entry.text))+' символов') for i,entry in enumerate(snapshot.entries)] or [(None,'Полка пуста')]
        choices=RadioList(values=values)
        info=TextArea(text=WARNING+'\nЛимит8 копий ×32 KiB; список показывает только дату и длину, не первую строку. Совпадающие явно сохранённые копии считаются отдельно.',read_only=True,wrap_lines=True,scrollbar=True,height=7)
        def chosen(kind):
            if not visible(info,choices):self.notice(ERROR);return
            entry=next((e for e in snapshot.entries if e.id==choices.current_value),None)
            if entry is not None:review(kind,entry)
        cancel=button('Отмена',handler=self.close_theme_picker);save=button('Копия ввода',handler=lambda:review('save'));load=button('Просмотр/загрузить',handler=lambda:chosen('load'));delete=button('Удалить',handler=lambda:chosen('delete'))
        listing=dialog(title='/drafts: сохранённые копии, не очередь',body=HSplit([info,choices]),buttons=[cancel,save,load,delete],with_background=True)
        self.shelf_choices=choices;self.shelf_snapshot=snapshot;self.shelf_save=lambda:review('save');self.shelf_load=lambda:chosen('load');self.shelf_delete=lambda:chosen('delete');self.shelf_store=shelf
        publish(listing,cancel);return False
