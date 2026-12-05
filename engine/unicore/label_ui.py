"""Explicit current-session display-name editing, never editor task submission."""
class LabelUI:
    def open_rename(self):
        from . import session_labels as labels
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.layout import HSplit
        def available():
            return (not self.state.busy and not self.state.closing and self.pending is None
                    and not self.managed_session() and not getattr(self.args,'_managed_layout',None)
                    and not getattr(self,'claude_selected',False) and self.agent is not None)
        if self.picker is not None or not available():
            self.notice(labels.ERROR);return False
        agent,store,sid,project=self.agent,getattr(self.agent,'store',None),self.session_id,self.project
        binding=(self.model,getattr(self,'config_path',None),getattr(agent,'provider',None))
        try:snapshot=labels.view(agent,sid=sid,project=project)
        except Exception:self.notice(labels.ERROR);return False
        if (self.picker is not None or not available() or self.agent is not agent or agent.store is not store
                or self.session_id!=sid or self.project!=project
                or (self.model,getattr(self,'config_path',None),agent.provider)!=binding
                or snapshot.agent is not agent or snapshot.store is not store
                or snapshot.state.session_id!=sid or snapshot.state.project!=project):
            self.notice(labels.ERROR);return False
        editor=TextArea(text=snapshot.state.label or '',multiline=False,height=1,prompt='Имя: ')
        consent=TextArea(text='Сессия: '+sid+'\nТекущее имя: '+(snapshot.state.label or '(не задано)')+'\n'+labels.WARNING+'\n1–80 символов / 256 UTF-8 байт. Tab: имя/предупреждение/кнопки; PgUp/PgDn: просмотр. Сохранить меняет имя, Убрать имя сохраняет tombstone; задача не отправляется.',read_only=True,scrollbar=True,wrap_lines=True)
        def same():
            return (self.picker is modal and available() and self.agent is agent and agent.store is store
                    and self.session_id==sid and self.project==project
                    and (self.model,getattr(self,'config_path',None),agent.provider)==binding)
        def save(clear=False):
            size=self.app.output.get_size()
            if not same() or size.columns<60 or size.rows<20 or consent.window not in self.app.layout.visible_windows or editor.window not in self.app.layout.visible_windows or (clear_button if clear else save_button).window not in self.app.layout.visible_windows:
                self.notice('Нужен актуальный видимый просмотр имени минимум 60×20. Ничего не изменено.');return False
            try:labels.change(agent,snapshot,None if clear else editor.text)
            except labels.LabelError as exc:
                self.close_theme_picker();self.notice(str(exc));return False
            except Exception:
                self.close_theme_picker();self.notice(labels.WRITE_ERROR);return False
            self.close_theme_picker();self.notice('Имя обновлено. Старые версии остаются в локальном журнале; каталог перечитывается заново.');return True
        cancel=button('Отмена',handler=self.close_theme_picker)
        save_button=button('Сохранить',handler=save);clear_button=button('Убрать имя',handler=lambda:save(True))
        modal=dialog(title='Имя текущей сессии',body=HSplit([editor,consent]),buttons=[cancel,save_button,clear_button],with_background=True)
        self.rename_editor,self.rename_consent,self.rename_save,self.rename_snapshot=editor,consent,save,snapshot
        self.picker=modal;self.app.layout.focus(cancel);self.app.invalidate();return True
