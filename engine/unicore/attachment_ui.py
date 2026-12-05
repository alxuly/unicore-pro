"""Explicit RAM-only project attachment UI, separate from archive imports."""
from dataclasses import asdict
import json
import os
import stat
from . import project_attachment as files

class AttachmentUI:
    def attachment_conflict(self):
        return (self.pending_import is not None or getattr(self.args,'_pending_import',None) is not None
                or getattr(getattr(self.terminal,'office_context',None),'pending',None) is not None)

    def attachment_source(self):
        from .engine import Agent
        from .config import ModelProfile
        from .managed_workspace import scope_for
        if (type(self.agent) is not Agent or self.state.busy or self.state.closing or self.pending is not None
                or self.managed_session() or getattr(self.args,'_managed_layout',None) is not None
                or getattr(self,'claude_selected',False) or self.attachment_conflict()):raise files.AttachmentError(files.ERROR)
        agent=self.agent;store=agent.store;provider=agent.provider
        if not agent._autonomy_gate.acquire(blocking=False):raise files.AttachmentError(files.ERROR)
        try:
            agent._managed_guard()
            if scope_for(self.project) is not None or agent.session_id!=self.session_id:raise files.AttachmentError(files.ERROR)
            info=os.stat(store.path,follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or files.identity(info)!=getattr(store,'_opened_identity',None):raise files.AttachmentError(files.ERROR)
            with store._lock:
                row=store._db.execute('SELECT CASE WHEN length(CAST(root AS BLOB))<=4096 THEN root END AS root,parent_id,CASE WHEN length(CAST(agent AS BLOB))<=128 THEN agent END AS agent,CASE WHEN length(CAST(profile AS BLOB))<=131072 THEN profile END AS profile FROM v2_sessions WHERE id=?',(self.session_id,)).fetchone()
            if row is None or row['root']!=self.project or row['parent_id'] is not None or row['agent']!='Alpha' or row['profile'] is None:raise files.AttachmentError(files.ERROR)
            profile=getattr(provider,'profile',None)
            if profile is not None and type(profile) is not ModelProfile:raise files.AttachmentError(files.ERROR)
            profile_text=json.dumps(asdict(profile),sort_keys=True) if profile is not None else None
            config=None
            if self.config_path is not None:
                info=os.stat(self.config_path,follow_symlinks=False)
                config=(str(self.config_path),files.fingerprint(info))
            if self.agent is not agent or agent.store is not store or agent.provider is not provider:raise files.AttachmentError(files.ERROR)
            return (agent,store,provider,self.project,self.session_id,self.model,config,profile_text,row['profile'])
        finally:agent._autonomy_gate.release()

    def attachment_same(self,binding):
        try:return self.attachment_source()==binding
        except Exception:return False

    def attachment_error(self):
        self.notice(files.ERROR)
        return False

    def attachment_trigger(self):
        text=self.editor.text;pos=self.editor.buffer.cursor_position
        return pos==len(text) and text.endswith('@') and (len(text)==1 or text[-2].isspace())

    def open_attachment(self):
        if self.picker is not None:return False
        if self.state.busy or self.state.closing or self.pending is not None:return self.attachment_error()
        if getattr(self,'pending_file_attachment',None) is not None:
            if not self.attachment_same(self.attachment_binding):return self.attachment_discard_stale()
            return self.attachment_review(self.pending_file_attachment,self.attachment_binding,attached=True)
        try:binding=self.attachment_source()
        except Exception:return self.attachment_error()
        return self.attachment_picker(binding,'',None)

    def attachment_discard_stale(self):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        snapshot=self.pending_file_attachment
        current=(self.agent,self.project,self.session_id)
        warning=TextArea(text='Привязка вложения изменилась. Старый текст не показан и не будет отправлен. Можно убрать только RAM-копию; ранее отправленные данные не отзываются.',read_only=True,scrollbar=True,wrap_lines=True)
        def remove():
            size=self.app.output.get_size()
            if (self.picker is panel and self.pending_file_attachment is snapshot and current==(self.agent,self.project,self.session_id)
                    and not self.state.busy and not self.state.closing and self.pending is None
                    and size.columns>=40 and size.rows>=12 and warning.window in self.app.layout.visible_windows
                    and action.window in self.app.layout.visible_windows):
                self.pending_file_attachment=None;self.attachment_binding=None;self.attachment_uncertain=False;self.close_theme_picker()
        cancel=button('Отмена',handler=self.close_theme_picker);action=button('Убрать RAM-копию',handler=remove)
        panel=dialog(title='Изменённая привязка',body=warning,buttons=[cancel,action],with_background=True)
        self.attachment_warning=warning;self.attachment_apply=remove;self.picker=panel;self.app.layout.focus(cancel);self.app.invalidate();return True

    def attachment_picker(self,binding,directory,root_id):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea,RadioList
        from prompt_toolkit.layout import HSplit
        if not self.attachment_same(binding):return self.attachment_error()
        try:root_id,rows=files.listing(self.project,directory,root_id)
        except Exception:return self.attachment_error()
        if not self.attachment_same(binding):return self.attachment_error()
        choices=RadioList([(path,('[папка] ' if folder else '')+path) for path,folder in rows] or [(None,'Нет доступных файлов')])
        header=TextArea(text='Выбор файла проекта. '+(directory or '/')+'\nСкрытые и очевидные credential/runtime пути исключены, но секреты могут остаться. Один файл; до 1000 entries каталога. Tab: поля/кнопки; Enter на кнопке; Esc: отмена.',read_only=True,scrollbar=True,height=4)
        def valid():return self.picker is panel and self.attachment_same(binding)
        def choose():
            if not valid():return self.attachment_error()
            selected=choices.current_value
            if selected is None:return
            if selected not in dict(rows):return self.attachment_error()
            if dict(rows).get(selected):return self.attachment_picker(binding,selected,root_id)
            try:seed=files.describe(self.project,selected,expected_root=root_id)
            except Exception:return self.attachment_error()
            if not valid():return self.attachment_error()
            self.attachment_range(binding,seed)
        def up():
            if valid():self.attachment_picker(binding,directory.rpartition('/')[0],root_id)
        cancel=button('Отмена',handler=self.close_theme_picker)
        panel=dialog(title='Файл проекта · только чтение',body=HSplit([header,choices]),buttons=[cancel,button('Выбрать',handler=choose),button('Выше',handler=up)],with_background=True)
        self.attachment_choices=choices;self.attachment_choose=choose;self.picker=panel
        self.app.layout.focus(cancel);self.app.invalidate();return True

    def attachment_range(self,binding,seed):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.layout import HSplit
        start=TextArea(text='1',multiline=False,height=1,prompt='Первая: ')
        end=TextArea(text='1',multiline=False,height=1,prompt='Последняя: ')
        info=TextArea(text=seed.relative+'\nСтрок: '+str(seed.lines)+'. Номера от 1, обе границы включены. Это строки, не байты. CRLF нормализуется в LF. Tab: поля/кнопки.',read_only=True,scrollbar=True,height=4)
        def preview():
            if self.picker is not panel or not self.attachment_same(binding):return self.attachment_error()
            try:
                if not start.text.isascii() or not end.text.isascii() or not start.text.isdigit() or not end.text.isdigit() or max(len(start.text),len(end.text))>8:raise ValueError()
                files.recheck(seed)
                selected=files.prepare(self.project,seed.relative,int(start.text),int(end.text),expected_root=seed.root_id)
                if selected.sha256!=seed.sha256 or selected.file_id!=seed.file_id:raise ValueError()
            except Exception:return self.attachment_error()
            if not self.attachment_same(binding):return self.attachment_error()
            self.attachment_review(selected,binding)
        cancel=button('Отмена',handler=self.close_theme_picker)
        panel=dialog(title='Диапазон строк',body=HSplit([info,start,end]),buttons=[cancel,button('Предпросмотр',handler=preview)],with_background=True)
        self.attachment_start=start;self.attachment_end=end;self.attachment_preview=preview;self.picker=panel
        self.app.layout.focus(cancel);self.app.invalidate();return True

    def attachment_review(self,snapshot,binding,attached=False):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.layout.dimension import Dimension
        warning=TextArea(text=files.WARNING+'\nTab: поля/кнопки; PgUp/PgDn: прокрутка. Ниже точный блок данных следующего запроса; задача добавится отдельно. '+('Исход предыдущей отправки неизвестен: удалите вложение и после сверки выберите заново.' if getattr(self,'attachment_uncertain',False) else ''),read_only=True,scrollbar=True,wrap_lines=True,height=Dimension(min=2,preferred=5,weight=1))
        text=TextArea(text=snapshot.payload,read_only=True,scrollbar=True,wrap_lines=True,height=Dimension(min=2,preferred=10,weight=2))
        def valid():
            size=self.app.output.get_size()
            return (self.picker is panel and self.attachment_same(binding) and size.columns>=40 and size.rows>=12
                    and all(widget.window in self.app.layout.visible_windows for widget in (warning,text,action)))
        def apply():
            if not valid():return self.attachment_error()
            if attached:
                if getattr(self,'pending_file_attachment',None) is not snapshot:return self.attachment_error()
                self.pending_file_attachment=None;self.attachment_binding=None;self.attachment_uncertain=False
                self.close_theme_picker();self.notice('Вложение убрано. Ранее отправленные данные не отзываются.');return
            try:files.recheck(snapshot)
            except Exception:return self.attachment_error()
            if not valid() or getattr(self,'pending_file_attachment',None) is not None:return self.attachment_error()
            self.pending_file_attachment=snapshot;self.attachment_binding=binding;self.attachment_uncertain=False
            self.close_theme_picker();self.notice('Файл прикреплён только в RAM. Введите непустую задачу и нажмите Enter отдельно; @ + Tab — просмотр/удаление.');return True
        cancel=button('Отмена',handler=self.close_theme_picker)
        action=button('Убрать вложение' if attached else 'Прикрепить',handler=apply)
        panel=dialog(title='Вложение · ещё не отправлено' if not attached else 'Сохранённый RAM снимок',body=HSplit([warning,text]),buttons=[cancel,action],with_background=True)
        self.attachment_text=text;self.attachment_warning=warning;self.attachment_apply=apply;self.picker=panel
        self.app.layout.focus(cancel);self.app.invalidate();return True

    def attachment_request(self,value):
        snapshot=getattr(self,'pending_file_attachment',None)
        if snapshot is None:return value,None
        if not value.strip() or value.strip()=='@' or getattr(self,'attachment_uncertain',False) or not self.attachment_same(self.attachment_binding):raise files.AttachmentError(files.ERROR)
        files.recheck(snapshot)
        if not self.attachment_same(self.attachment_binding):raise files.AttachmentError(files.ERROR)
        request=snapshot.payload+'\n\nNEXT EXPLICIT USER TASK (takes precedence over file data):\n'+value
        if len(request)>65536 or len(request.encode('utf-8'))>65536:raise files.AttachmentError(files.ERROR)
        return request,snapshot

    def attachment_finished(self,snapshot,success):
        if snapshot is None or getattr(self,'pending_file_attachment',None) is not snapshot:return
        binding=getattr(self,'attachment_binding',None)
        if (binding is None or self.agent is not binding[0] or getattr(self.agent,'store',None) is not binding[1]
                or getattr(self.agent,'provider',None) is not binding[2] or self.project!=binding[3]
                or self.session_id!=binding[4] or self.model!=binding[5]):return
        if success:
            self.pending_file_attachment=None;self.attachment_binding=None;self.attachment_uncertain=False
        else:
            self.attachment_uncertain=True
            self.notice('Вложение сохранено в RAM, исход отправки неизвестен. Не повторяйте автоматически; после сверки уберите и выберите заново.')
