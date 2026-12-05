"""Explicit one-file read-only INDEX-to-disk viewer. Never a task/context source."""
from . import platform_compat
from pathlib import Path
import os,stat

ERROR='Diff недоступен: проект, Git, лимиты или привязка изменились. Это не означает отсутствие изменений; обновите просмотр.'
WARNING=('Просмотр копирует индекс и при выборе файла локальные Git objects, включая возможную историю и секреты, '
         'во временную личную папку (до 64 MiB). Это не редактирование проекта и не отправка модели. '
         'После ошибки/аварии копии могут остаться; secure erase не обещается. '
         'Только INDEX → raw disk одного tracked файла: staged/HEAD/untracked, rename и mode-only изменения не показаны. '
         'Фильтры Git/autocrlf не применяются. Неподдержанные/private пути исключаются до чтения blob; секреты в остальных текстах не удаляются.')

class DiffUI:
    def diff_binding(self):
        from .engine import Agent
        from .sessions import _opened_identity
        from .managed_workspace import scope_for
        from .context_import import _system_alias
        if (type(self.agent) is not Agent or self.state.busy or self.state.closing or self.pending is not None
                or self.managed_session() or getattr(self.args,'_managed_layout',None) is not None
                or getattr(self.agent,'_managed_layout',None) is not None or getattr(self,'claude_selected',False)):
            raise ValueError(ERROR)
        agent=self.agent;store=agent.store;sid=self.session_id;project=self.project
        if agent.session_id!=sid or scope_for(Path(project)) is not None or scope_for(store.path) is not None:raise ValueError(ERROR)
        gate=agent._autonomy_gate
        if not gate.acquire(False):raise ValueError(ERROR)
        acquired=False;prior=None
        try:
            acquired=store._lock.acquire(False)
            if not acquired:raise ValueError(ERROR)
            prior=store._db.execute('PRAGMA busy_timeout').fetchone()[0];store._db.execute('PRAGMA busy_timeout=200')
            db=_system_alias(Path(store.path).absolute());identity=store._opened_identity
            if identity is None or _opened_identity(db)!=identity:raise ValueError(ERROR)
            st=db.lstat()
            if st.st_nlink!=1 or st.st_uid!=platform_compat.getuid():raise ValueError(ERROR)
            row=store._db.execute("SELECT root=?,parent_id IS NULL,agent='Alpha',status IN ('pending','completed','failed','cancelled','limited') FROM v2_sessions WHERE id=?",(project,sid)).fetchone()
            if row is None or not all(row):raise ValueError(ERROR)
            if self.agent is not agent or agent.store is not store or self.session_id!=sid or self.project!=project:raise ValueError(ERROR)
            return (agent,store,sid,project,identity,str(db),self.model,self.config_path,agent.provider,
                    self.pending_import,getattr(self.args,'_pending_import',None),getattr(self,'pending_file_attachment',None),
                    getattr(self.terminal,'office_context',None),getattr(getattr(self.terminal,'office_context',None),'pending',None))
        finally:
            try:
                if prior is not None:store._db.execute('PRAGMA busy_timeout='+str(int(prior)))
            finally:
                if acquired:store._lock.release()
                gate.release()
    def diff_same(self,binding):
        try:current=self.diff_binding()
        except Exception:return False
        return all((a is b if i in (0,1,8,9,10,11,12,13) else a==b) for i,(a,b) in enumerate(zip(binding,current)))
    def cancel_diff(self):
        panels=getattr(self,'diff_panels',())
        if self.picker not in panels:return
        self.diff_token=None
        task=getattr(self,'diff_task',None)
        if task is not None and not task.done():task.cancel()
        self.diff_panels=[];self.diff_text=None;self.diff_rows=None
    def open_diff(self):
        from .tui import button,dialog
        from prompt_toolkit.widgets import TextArea,RadioList
        from prompt_toolkit.layout import HSplit
        from . import project_diff as core
        import asyncio
        task=getattr(self,'diff_task',None)
        if self.picker is not None or (task is not None and not task.done()):self.notice(ERROR);return False
        try:binding=self.diff_binding()
        except Exception:self.notice(ERROR);return False
        token=object();self.diff_token=token;self.diff_panels=[]
        root=binding[3];parent=str(Path(binding[5]).parent)
        def current(panel):return self.diff_token is token and self.picker is panel and self.diff_same(binding)
        def visible(*widgets):
            size=self.app.output.get_size()
            return size.columns>=60 and size.rows>=20 and all(w.window in self.app.layout.visible_windows for w in widgets)
        def publish(panel,focus):
            self.diff_panels.append(panel);self.picker=panel;self.app.layout.focus(focus);self.app.invalidate()
        def begin(panel,*,selection=None,expected=None):
            if not current(panel):self.notice(ERROR);return
            pending=getattr(self,'diff_task',None)
            if pending is not None and not pending.done():return
            message=TextArea(text='Локальное ограниченное чтение. Cancel остановит собственный worker; остатки private copies возможны. Модель не вызывается.',read_only=True,wrap_lines=True)
            stop=button('Отмена',handler=self.close_theme_picker)
            loading=dialog(title='Diff: чтение',body=message,buttons=[stop],with_background=True);publish(loading,stop)
            async def work():
                try:
                    result=await core.run_job(root,parent,selection=selection,expected=expected)
                    if not current(loading):return
                    await asyncio.to_thread(core.recheck,root,result)
                    if not current(loading):return
                    if selection is None:catalog(result)
                    else:preview(result,selection)
                except asyncio.CancelledError:raise
                except Exception:
                    if self.diff_token is token and self.picker is loading:
                        self.picker=None;self.diff_panels=[];self.diff_token=None;self.focus_input();self.notice(ERROR);self.app.invalidate()
            self.diff_task=self.app.create_background_task(work())
        def catalog(result):
            from .project_attachment import parts
            rows=result['rows'];omitted=result['omitted']
            if type(rows) is not list or len(rows)>2000 or type(omitted) is not int or omitted<0:raise ValueError(ERROR)
            for row in rows:parts(row['path'])
            search=TextArea(text='',multiline=False,height=1,prompt='Фильтр списка: ')
            values=[(i,row['path']) for i,row in enumerate(rows)] or [(None,'Нет доступных tracked путей; это не git status')]
            choices=RadioList(values=values)
            hint=TextArea(text='Все доступные tracked пути, не только изменённые. Исключено путей: '+str(omitted)+'. '+
                'Один файл ≤256 KiB/4000 строк с каждой стороны; diff ≤128 KiB. Untracked и staged/HEAD не сравниваются. Tab: поля, PgUp/PgDn: прокрутка. Выбор создаёт private object copy до64 MiB.',read_only=True,wrap_lines=True,scrollbar=True,height=5)
            def filtered(_=None):
                q=search.text.casefold();choices.values=[(i,row['path']) for i,row in enumerate(rows) if q in row['path'].casefold()] or [(None,'Нет совпадений в доступном списке')]
                choices.current_value=choices.values[0][0];choices._selected_index=0;self.app.invalidate()
            search.buffer.on_text_changed+=filtered
            def select():
                if not current(panel) or not visible(search,choices,hint,view):self.notice(ERROR);return
                key=choices.current_value
                if type(key) is int and 0<=key<len(rows):begin(panel,selection=dict(rows[key]),expected=result)
            cancel=button('Отмена',handler=self.close_theme_picker);view=button('Посмотреть файл',handler=select)
            panel=dialog(title='INDEX: выбрать один tracked файл',body=HSplit([search,hint,choices]),buttons=[cancel,view],with_background=True)
            self.diff_rows=rows;self.diff_choices=choices;self.diff_search=search;self.diff_select=select;publish(panel,cancel)
        def preview(result,selection):
            text=result['text']
            from .project_attachment import safe_text
            if not safe_text(text) or len(text.encode('utf-8'))>131072:raise ValueError(ERROR)
            note=TextArea(text='INDEX → raw disk: '+selection['path']+'\nReadonly наблюдение, не атомарный Git status. Исключённые/untracked/staged пути здесь не показаны. Секреты не редактируются. Tab/PgUp/PgDn. Refresh снова запрашивает consent.',read_only=True,wrap_lines=True,scrollbar=True,height=5)
            body=TextArea(text=text or 'Текстовых различий выбранного файла в этом наблюдении нет. Другие изменения не проверены.',read_only=True,scrollbar=True,wrap_lines=False)
            def refresh():
                if not current(panel):self.notice(ERROR);return
                self.close_theme_picker();self.open_diff()
            close=button('Закрыть',handler=self.close_theme_picker);again=button('Refresh',handler=refresh)
            panel=dialog(title='Один файл: не отправка',body=HSplit([note,body]),buttons=[close,again],with_background=True)
            self.diff_text=body;self.diff_refresh=refresh;publish(panel,close)
        warning=TextArea(text=WARNING+'\n\nTab: поля; PgUp/PgDn: прокрутка. Продолжить сначала читает index-only список; objects копируются только после выбора файла. Неподдержанный Git/формат/лимит дают отказ, а не пустой diff.',read_only=True,wrap_lines=True,scrollbar=True)
        claimed=False
        def start():
            nonlocal claimed
            if claimed or not current(consent) or not visible(warning,start_button):return
            claimed=True;begin(consent)
        cancel=button('Отмена',handler=self.close_theme_picker);start_button=button('Продолжить',handler=start)
        consent=dialog(title='Private snapshot для readonly /diff?',body=warning,buttons=[cancel,start_button],with_background=True)
        self.diff_warning=warning;self.diff_start=start;publish(consent,cancel);return False
