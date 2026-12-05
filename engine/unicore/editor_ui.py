"""Two explicit consents around a foreground editor; never submit returned text."""
class ExternalEditorUI:
    def open_editor(self):
        from . import platform_compat
        if platform_compat.IS_WINDOWS:   # no directory descriptors or draft store there: Notepad flow
            from .windows_editor import open_editor
            return open_editor(self)
        from .external_editor import Handoff,ERROR,WARNING
        import json
        from .drafts import DraftStore
        from .engine import Agent
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea,RadioList
        from prompt_toolkit.layout import HSplit
        store=getattr(self,'draft_store',None)
        def available():
            return (type(store) is DraftStore and type(self.agent) is Agent and getattr(self,'draft_store',None) is store and self.draft_same()
                    and not self.draft_conflict and store.data['pending'] is None
                    and not self.state.busy and not self.state.closing and self.pending is None
                    and not self.managed_session() and not getattr(self.args,'_managed_layout',None)
                    and not getattr(self,'claude_selected',False))
        if self.picker is not None or not available():self.notice('Внешний редактор недоступен: нужен обычный idle ввод с действующим сохранением, без конфликта или неизвестной задачи.');return False
        original=self.editor.text
        if not self.draft_flush() or not available() or store.data['editor']!=original:self.notice(ERROR);return False
        captured=(self.agent,self.agent.store,self.session_id,self.project,self.model,self.config_path,self.agent.provider,
                  self.draft_generation,store.data['revision'],self.pending_import,
                  getattr(self.terminal.office_context,'pending',None),getattr(self,'pending_file_attachment',None))
        def same(revision=None):
            expected=captured if revision is None else captured[:8]+(revision,)+captured[9:]
            current=(self.agent,self.agent.store,self.session_id,self.project,self.model,self.config_path,self.agent.provider,
                     self.draft_generation,store.data['revision'],self.pending_import,
                     getattr(self.terminal.office_context,'pending',None),getattr(self,'pending_file_attachment',None))
            return (available() and self.editor.text==original and all(
                (a is b if i in (0,1,6,9,10,11) else a==b) for i,(a,b) in enumerate(zip(expected,current))))
        path=TextArea(text='',multiline=False,height=1,prompt='Абсолютный путь программы: ')
        presets=RadioList(values=[('generic','Обычная программа: только файл'),('vim-macos','Vim на Mac: фиксированный startup preset')],default='generic')
        info=TextArea(text=WARNING+'\nGeneric: executable + файл. Vim preset: только /usr/bin/vim на Mac и фиксированные startup options. Без произвольных flags, shell или поиска PATH. Tab: поля; PgUp/PgDn: предупреждение.',read_only=True,scrollbar=True,wrap_lines=True)
        def visible(*widgets):
            size=self.app.output.get_size()
            return size.columns>=60 and size.rows>=20 and all(w.window in self.app.layout.visible_windows for w in widgets)
        def choose():
            if self.picker is not selection or not same() or not visible(path,presets,info,choose_button):self.notice(ERROR);return
            selected_preset=presets.current_value;selected_path=path.text
            try:handoff=Handoff(store,selected_path,original,preset=selected_preset)
            except Exception:self.notice(ERROR);return
            if self.picker is not selection or not same() or presets.current_value!=selected_preset or path.text!=selected_path:handoff.close();self.notice(ERROR);return
            command=handoff.command
            def command_same():
                return (handoff.command is command and presets.current_value==selected_preset and path.text==selected_path)
            launched=False
            consent=TextArea(text=WARNING+'\n\nРежим: '+command.preset+'\nТочный argv (каждый аргумент в JSON-кавычках, не shell):\n'+'\n'.join(json.dumps(arg,ensure_ascii=False) for arg in command.argv)+'\n\nHOME/XDG и cwd: отдельная scratch-папка. Только текущий ввод, не история или ожидающие вложения. Программа не ограничена этими путями. Исходный временный файл удаляется после возврата, включая in-place правки; замены/backup могут остаться. Это не восстановление внешних правок. LC_ALL=C; файл UTF-8, поддержка кодировки зависит от программы. Vim preset ограничивает только startup defaults; пользователь внутри Vim может менять настройки, запускать команды/плагины/сеть. Это не sandbox. Tab/PgUp/PgDn.',read_only=True,scrollbar=True,wrap_lines=True)
            def launch():
                nonlocal launched
                if launched or getattr(self,'external_editor_running',False):return
                if self.picker is not panel or not same() or not command_same() or not visible(consent,start_button):self.notice(ERROR);return
                launched=True
                try:
                    store.verify()
                    if store.data['editor']!=original:raise ValueError()
                    handoff.prepare()
                    if self.picker is not panel or not same() or not command_same():raise ValueError()
                except Exception:handoff.close();self.notice(ERROR);return
                self.external_editor_running=True
                async def work():
                    from prompt_toolkit.application import in_terminal
                    import asyncio
                    try:
                        async with in_terminal():
                            if self.picker is not panel or not same() or not command_same():raise ValueError()
                            code=await handoff.run()
                        if code!=0 or self.picker is not panel or not same() or not command_same():raise ValueError()
                        returned=handoff.read()
                        if self.picker is not panel or not same() or not command_same():raise ValueError()
                        preview=TextArea(text=returned,read_only=True,scrollbar=True,wrap_lines=True)
                        warning=TextArea(text='Это только новый ввод, не задача. Применить заменит и сохранит черновик. Cancel оставляет исходный. Затем отправка требует отдельного Enter. Tab/PgUp/PgDn. Внешние копии могут остаться.',read_only=True,scrollbar=True,wrap_lines=True,height=5)
                        def apply():
                            if self.picker is not review or not same() or not command_same() or not visible(preview,warning,apply_button):self.notice(ERROR);return False
                            try:
                                store.verify();store.write(returned,None)
                            except Exception:
                                if getattr(self,'draft_store',None) is store:self.draft_conflict=True;self.draft_status='Черновик: конфликт'
                                if self.picker is review:self.close_theme_picker()
                                self.notice('Запись нового черновика не подтверждена; возможно, на диске уже новая копия. Проверьте /draft. Автоматического применения нет.');return False
                            if not same(revision=captured[8]+1) or not command_same() or store.data['editor']!=returned:
                                if getattr(self,'draft_store',None) is store:self.draft_conflict=True;self.draft_status='Черновик: конфликт'
                                if self.picker is review:self.close_theme_picker()
                                self.notice('Черновик записан в исходную сессию, но окно изменилось. Новый ввод здесь не применён; требуется сверка /draft.');return False
                            self.editor.text=returned
                            self.close_theme_picker();self.draft_status='Черновик: сохранён';return True
                        cancel=button('Отмена',handler=self.close_theme_picker);apply_button=button('Применить',handler=apply)
                        review=dialog(title='Точный новый ввод: не отправка',body=HSplit([warning,preview]),buttons=[cancel,apply_button],with_background=True)
                        self.external_editor_preview=preview;self.external_editor_apply=apply
                        self.picker=review;self.app.layout.focus(cancel);self.app.invalidate()
                    except asyncio.CancelledError:raise
                    except Exception:
                        if self.picker is panel:self.picker=None;self.app.layout.focus(self.editor)
                        self.notice(ERROR)
                    finally:
                        handoff.close();self.external_editor_running=False
                        self.notice('Scratch-папка или созданные программой копии могли остаться; автоматического удаления папки нет.')
                        self.app.invalidate()
                self.external_editor_task=self.app.create_background_task(work())
            cancel=button('Отмена',handler=self.close_theme_picker);start_button=button('Запустить',handler=launch)
            panel=dialog(title='Передать ввод внешней программе?',body=consent,buttons=[cancel,start_button],with_background=True)
            self.external_editor_consent=consent;self.external_editor_launch=launch;self.external_editor_handoff=handoff
            self.picker=panel;self.app.layout.focus(cancel);self.app.invalidate()
        cancel=button('Отмена',handler=self.close_theme_picker);choose_button=button('Далее',handler=choose)
        selection=dialog(title='Внешний редактор: явный выбор',body=HSplit([path,presets,info]),buttons=[cancel,choose_button],with_background=True)
        self.external_editor_path=path;self.external_editor_presets=presets;self.external_editor_choose=choose
        self.picker=selection;self.app.layout.focus(cancel);self.app.invalidate();return False
