""
import os
import threading

from .terminal_ui import clean, cells, fit


def _rgb(value):
    return '#' + ''.join(f'{int(v):02x}' for v in value.split(';'))


class ModelsUI:
    # ------------------------------------------------------------------ state

    def _models_current(self):
        from .connections import read_profile
        provider = getattr(self.agent, 'provider', None) if self.agent is not None else None
        profile = getattr(provider, 'profile', None)
        from .config import ModelProfile
        if type(profile) is ModelProfile:
            return profile
        if self.config_path is None:
            return None
        profile, _ = read_profile(self.config_path)
        return profile

    def _models_host(self):
        ""
        bound = (isinstance(self.connection_info.get('binding_view'), dict) or self.managed_session()
                 or getattr(self.args, 'model_source', None) == 'host' or getattr(self.args, '_managed_layout', None)
                 or getattr(self.args, 'managed_office_fresh', False) or getattr(self.args, 'managed_office_resume', False))
        if not bound:
            return None
        view = self.connection_info.get('binding_view') or {}
        return {'main': self.model, 'published': view.get('published_model'),
                'routes': [clean(str(route)) for route in self.connection_info.get('helpers', [])]}

    def _models_key_state(self):
        from . import keystore
        from .model_catalog import load_servers
        state = {'nvidia': keystore.has_key(keystore.NVIDIA), 'openai': keystore.has_key(keystore.OPENAI)}
        for server in load_servers():
            state['custom:' + server.slug] = (keystore.has_key(keystore.slot_for_env(server.key_env))
                                              if server.key_env else True)
        return state

    def _models_state_dir(self):
        return getattr(self.terminal.ui, 'state_dir', None)

    # ------------------------------------------------------------------ window

    def open_model_picker(self, query='', notice=''):
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea, Label
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.data_structures import Point
        from .model_catalog import build_rows, load_cache
        if self.pending is not None or self.state.closing:
            return False
        host = self._models_host()
        self.models_host = host
        self.models_current = self._models_current()
        self.models_keys = self._models_key_state() if host is None else {}
        self.models_all = build_rows(self.models_current, key_state=self.models_keys,
                                     cache=load_cache(self._models_state_dir()), host=host)
        self.models_rows, self.models_index = [], 0
        self.models_message = notice
        search = TextArea(text=query, multiline=False, height=1, prompt=' Поиск: ')
        self.models_search = search
        search.buffer.on_text_changed += lambda _: self._models_filter()
        control = FormattedTextControl(self._models_fragments, focusable=False,
                                       get_cursor_position=lambda: Point(0, self._models_line()))
        rows = self.app.output.get_size().rows if hasattr(self, 'app') else 40
        listing = Window(control, wrap_lines=False,
                         height=lambda: Dimension(min=4, preferred=self._models_line_count(), max=max(4, rows - 14)))
        info = Window(FormattedTextControl(self._models_info), height=Dimension(min=1, max=3), wrap_lines=True)
        from prompt_toolkit.layout import VSplit
        details = Window(FormattedTextControl(self._models_card), width=Dimension(preferred=40, max=44), wrap_lines=True)
        columns = VSplit([listing, Window(width=1, char='│', style='class:hint'), details], padding=1)
        hint = Label('↑↓ — выбор · Enter — переключить · набор текста — поиск · Tab — кнопки · Esc — закрыть')
        keys = KeyBindings()

        @keys.add('up')
        def _up(event):
            self._models_move(-1)

        @keys.add('down')
        def _down(event):
            self._models_move(1)

        @keys.add('pageup')
        def _pgup(event):
            self._models_move(-8)

        @keys.add('pagedown')
        def _pgdown(event):
            self._models_move(8)

        from prompt_toolkit.filters import Condition

        @keys.add('delete', filter=Condition(lambda: search.buffer.cursor_position >= len(search.buffer.text)))
        def _delete(event):
            self._models_remove()
        search.control.key_bindings = keys
        search.buffer.accept_handler = lambda _: self._models_enter() or True
        buttons = [button('Переключить', handler=self._models_enter)]
        if host is None:
            buttons.append(button('Настроить OpenAI', handler=lambda: self.models_key_dialog('openai')))
            buttons.append(button('Свой сервер', handler=self.models_server_dialog))
        buttons += [button('Подробно', handler=self._models_details), button('Закрыть', handler=self.close_theme_picker)]
        title = 'Модель · ' + ('только просмотр, маршрут у HOST' if host is not None else 'выбор и настройка')
        modal = dialog(title=title, body=HSplit([search, columns, info, hint]), buttons=buttons,
                       with_background=False, preferred_width=150)
        self.models_modal = modal
        self.picker = modal
        self._picker_floats = modal
        self._models_filter()
        self.app.layout.focus(search)
        self.app.invalidate()
        if host is None:
            self._models_refresh_stale()
        return True

    def _models_open(self):
        return self.picker is not None and self.picker is getattr(self, 'models_modal', None)

    def _models_rebuild(self, notice=None):
        from .model_catalog import build_rows, load_cache
        if not self._models_open():
            return
        selected = self.models_rows[self.models_index] if self.models_rows else None
        self.models_keys = self._models_key_state()
        self.models_all = build_rows(self.models_current, key_state=self.models_keys,
                                     cache=load_cache(self._models_state_dir()), host=self.models_host)
        if notice is not None:
            self.models_message = notice
        self._models_filter(keep=selected)

    def _models_filter(self, keep=None):
        from .model_catalog import filter_rows, Row
        rows = filter_rows(self.models_all, self.models_search.text)
        from . import download_ui          # a live download shows at the very top: «⤓ model · качается N%»
        record = download_ui.state(self)
        if record is not None:
            rows = [Row('action', '', download_ui.row_label(record), note='открыть окно загрузки', action='local:download')] + list(rows)
        self.models_rows = rows
        selectable = [i for i, row in enumerate(self.models_rows) if row.selectable]
        index = next((i for i in selectable if keep is not None and self.models_rows[i] == keep), None)
        if index is None and not self.models_search.text.strip():
            index = next((i for i in selectable if 'текущая' in self.models_rows[i].badges), None)
        self.models_index = index if index is not None else (selectable[0] if selectable else 0)
        if hasattr(self, 'app'):
            self.app.invalidate()

    def _models_move(self, step):
        rows = self.models_rows
        selectable = [i for i, row in enumerate(rows) if row.selectable]
        if not selectable:
            return
        position = selectable.index(self.models_index) if self.models_index in selectable else 0
        self.models_index = selectable[max(0, min(len(selectable) - 1, position + step))]
        self.app.invalidate()

    def _models_line(self):
        """Screen line of the selected row (groups after the first take a blank line above them)."""
        line = 0
        for i, row in enumerate(self.models_rows):
            if row.kind == 'group' and i:
                line += 1
            if i == self.models_index:
                return line
            line += 1
        return 0

    def _models_line_count(self):
        return max(1, len(self.models_rows) + sum(1 for i, row in enumerate(self.models_rows) if row.kind == 'group' and i))

    def _models_styles(self):
        p = self.ui.palette
        key = tuple(sorted(p.items()))
        cached = getattr(self, '_models_style_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        bg, text, accent, dim = (_rgb(p[name]) for name in ('background', 'text', 'accent', 'dim'))
        from .terminal_ui import role_colors
        styles = {'group': f'{accent} bold', 'name': text, 'dim': dim,
                  'action': role_colors(getattr(self.ui, 'shown_theme', self.ui.theme), text, dim)['info'],     # a row that does something
                  # badges are filled plaques: regular letters (bold on a fill is fat and smeared in macOS Terminal)
                  'бесплатно': 'bg:#2f8f5b #ffffff', 'текущая': f'bg:{accent} {bg}', 'без ключа': 'bg:#2f8f5b #ffffff',
                  'нужен ключ': f'bg:#e8a33d #1b1205', 'через HOST': f'bg:{dim} {bg}',
                  'selected': 'class:selected'}
        self._models_style_cache = (key, styles)
        return styles

    def _models_fragments(self):
        from .model_catalog import window_label
        st = self._models_styles()
        width = max(40, min(self.app.output.get_size().columns - 10, 100)) if hasattr(self, 'app') else 96
        fragments = []
        if not self.models_rows:
            return [(st['dim'], '  Ничего не найдено. Сотрите поиск или добавьте свой сервер.\n')]
        # One column for the names, so the badges of every model line up.
        models = [row for row in self.models_rows if row.kind not in ('group', 'note', 'action')]
        widest_badges = max((sum(cells(b) + 3 for b in row.badges) for row in models), default=0)
        column = min(max((cells(row.text) + 4 for row in models), default=10), max(14, width - widest_badges - 10))
        for i, row in enumerate(self.models_rows):
            chosen = i == self.models_index
            base = (st['selected'] + ' ') if chosen else ''
            handler = self._models_mouse(i)
            if row.kind == 'group':
                if i:
                    fragments.append(('', '\n'))
                fragments.append((st['group'], ' ' + row.text + ' ', handler))
                for badge in row.badges:
                    fragments.append((st.get(badge, st['dim']), ' ' + badge + ' ', handler))
                if row.note:
                    fragments.append((st['dim'], '  ' + fit(row.note, max(1, width - cells(row.text) - 20)).rstrip(), handler))
                fragments.append(('', '\n'))
                continue
            if row.kind == 'note':
                fragments.append((st['dim'], '    ' + fit(row.text, width - 4).rstrip() + '\n', handler))
                continue
            if row.kind == 'action':
                line = ('  ▸ ' if chosen else '    ') + '+ ' + row.text
                fragments.append((base + st['action'], line + ' ' * max(0, width - cells(line)), handler))
                fragments.append(('', '\n'))
                continue
            mark = '▸ ' if chosen else '  '
            current = 'текущая' in row.badges
            name = mark + ('● ' if current else '  ') + row.text
            badges = [b for b in row.badges]
            badge_cells = sum(cells(b) + 3 for b in badges)
            context = window_label(row.context)
            right = (context + ' ' if context else '')
            note = ('· ' + row.note) if row.note else ''
            room = width - badge_cells - cells(right) - 2
            shown = fit(name, max(10, min(column, room))).rstrip()
            shown += ' ' * max(0, min(column, room) - cells(shown))
            fragments.append((base + st['name'] + (' bold' if current else ''), shown, handler))
            for badge in badges:
                fragments.append(('', ' ', handler))
                fragments.append((st.get(badge, st['dim']), ' ' + badge + ' ', handler))
            used = cells(shown) + badge_cells
            tail = ' ' + right + note
            tail = fit(tail, max(0, width - used)).rstrip() if width - used > 4 else ''
            fragments.append((base + st['dim'], tail + ' ' * max(0, width - used - cells(tail)), handler))
            fragments.append(('', '\n'))
        return fragments

    def _models_mouse(self, index):
        def handler(mouse_event):
            from prompt_toolkit.mouse_events import MouseEventType
            if mouse_event.event_type == MouseEventType.MOUSE_UP and 0 <= index < len(self.models_rows) and self.models_rows[index].selectable:
                again = self.models_index == index
                self.models_index = index
                if again:
                    self._models_enter()
                self.app.invalidate()
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                self._models_move(-1); return None
            if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                self._models_move(1); return None
            return NotImplemented
        return handler

    def _models_info(self):
        st = self._models_styles()
        if self.models_message:
            return [(st['name'], ' ' + self.models_message)]
        row = self.models_rows[self.models_index] if 0 <= self.models_index < len(self.models_rows) else None
        if row is None or not row.selectable:
            return [(st['dim'], ' ')]
        if row.kind == 'readonly':
            return [(st['dim'], ' Маршрут выбирает HOST. Здесь он не переключается — откройте HOST.')]
        if row.kind == 'action':
            return [(st['dim'], ' Enter — ' + row.text.lower())]
        from urllib.parse import urlsplit
        host = urlsplit(row.base_url).netloc
        parts = [host]
        if 'текущая' in row.badges:
            parts.append('эта модель сейчас отвечает')
        elif 'нужен ключ' in row.badges:
            parts.append('Enter — ввести ключ')
        else:
            parts.append('Enter — новая сессия с этой моделью, разговор переносится')
        if self._models_removable(row):
            parts.append('Delete — удалить с диска')
        return [(st['dim'], ' ' + ' · '.join(parts))]

    def _models_card(self):
        """The highlighted model at a glance, on the right of the list: window, price, key, limits, abilities."""
        st = self._models_styles()
        row = self.models_rows[self.models_index] if 0 <= self.models_index < len(self.models_rows) else None
        if row is None or row.kind not in ('model', 'readonly'):
            return [(st['dim'], 'Выберите модель в списке:\nздесь будут её окно, цена,\nключ и ограничения.')]
        from .model_catalog import window_label
        free = 'бесплатно' in row.badges
        lines = [(st['name'], row.text + '\n\n')]
        facts = [('Окно', (window_label(row.context) + ' токенов') if row.context else 'не сообщается — уточнится по ответу сервера'),
                 ('Цена', 'бесплатно' if free else ('ваш сервер' if row.provider.startswith('custom') else 'по тарифу провайдера')),
                 ('Ключ', 'нужен — Enter, чтобы ввести' if 'нужен ключ' in row.badges else ('есть' if row.key_env else 'не нужен'))]
        if row.provider == 'nvidia':
            facts.append(('Лимит', '40 запросов в минуту на ключ'))
        try:
            from .images import VISION_NAMES
            if any(name in row.text.lower() for name in VISION_NAMES):
                facts.append(('Умеет', 'код, инструменты, картинки'))
        except Exception:  # noqa: BLE001
            pass
        if 'текущая' in row.badges:
            facts.append(('Сейчас', 'эта модель отвечает в сессии'))
        for label, value in facts:
            lines += [(st['dim'], label.ljust(8)), ('', value + '\n')]
        if row.note:
            lines += [('', '\n'), (st['dim'], row.note)]
        if free and row.provider == 'nvidia':
            lines += [('', '\n\n'), (st['dim'], 'Для Workflow — до 3 исполнителей:\nбольше упрётся в лимит запросов.')]
        return lines

    def _models_removable(self, row):
        """A model of this computer's Ollama: it can be deleted from the disk."""
        from urllib.parse import urlsplit
        from .local_models import RUNNERS, base
        from .model_catalog import is_loopback
        if row is None or row.kind != 'model' or not row.base_url:
            return False
        parts = urlsplit(row.base_url)
        return is_loopback(parts.hostname or '') and parts.port == urlsplit(base(RUNNERS[0])).port

    def _models_remove(self):
        row = self.models_rows[self.models_index] if 0 <= self.models_index < len(self.models_rows) else None
        if not self._models_removable(row):
            self.models_message = 'Delete удаляет модели Ollama этого компьютера; эта строка — не она.'
            self.app.invalidate()
            return
        from . import local_models
        current = getattr(self.models_current, 'model', '') or ''
        provider = row.provider
        self.close_theme_picker()

        def back():
            self.open_model_picker()
            self._models_refresh(provider, force=True)
        local_models.remove(self, row.text, current, after=back)

    def _models_details(self):
        self.close_theme_picker()
        self.show_models(None)

    # ------------------------------------------------------------------ choosing

    def _models_enter(self):
        if not self._models_open() or not self.models_rows:
            return
        row = self.models_rows[self.models_index]
        if not row.selectable:
            return
        self.models_message = ''
        if row.kind == 'readonly':
            self.models_message = 'Маршрут выбирает HOST: главное меню HOST → модель (main) и маршруты Office.'
            self.app.invalidate(); return
        if row.kind == 'action':
            kind, _, target = row.action.partition(':')
            if kind == 'key':
                return self.models_key_dialog(target)
            if row.action == 'setup:openai':
                return self.models_key_dialog('openai')
            if row.action == 'setup:custom':
                return self.models_server_dialog()
            if kind == 'refresh':
                return self._models_refresh(target, force=True)
            if kind == 'local':
                from .local_models import picker_action
                return picker_action(self, target)
            return
        if 'текущая' in row.badges:
            self.models_message = 'Эта модель уже отвечает в этой сессии.'
            self.app.invalidate(); return
        if 'нужен ключ' in row.badges:
            provider = row.provider if not row.provider.startswith('custom:') else row.provider
            return self.models_key_dialog(provider, then=row)
        self.models_switch(row)

    def _models_blocker(self):
        """navigation_blocker, except that context carried by an earlier switch may move on with the next one."""
        carried = self.pending_import is not None and self.pending_import is getattr(self, '_carried_import', None)
        if not carried:
            return self.navigation_blocker()
        saved = (self.pending_import, getattr(self.args, '_pending_import', None))
        self.pending_import = self.args._pending_import = None
        try:
            return self.navigation_blocker()
        finally:
            self.pending_import, self.args._pending_import = saved

    def models_switch(self, row):
        from .model_catalog import profile_for, write_profile
        from .model_switch import ModelSwitch, carry_preview
        reason = self._models_blocker()
        if reason:
            self.models_message = reason
            self.app.invalidate(); return False
        from . import keystore
        if row.key_env and not keystore.load_into_env(row.key_env):
            return self.models_key_dialog(row.provider, then=row)
        try:
            profile = profile_for(row, self.models_current)
            path = write_profile(profile)
            from .web_shell import remember_profile
            remember_profile(path)            # the next start (terminal or app) opens on this model (3.12: no default)
        except (ValueError, OSError) as exc:
            self.models_message = 'Профиль не записан: ' + clean(str(exc))[:200]
            self.app.invalidate(); return False
        if self.agent is None:
            self.exit_with_draft(result={'profile': path, 'selected_profile': profile, 'model_source': None,
                                         'project': self.project})
            return True
        carried = self.pending_import if self.pending_import is getattr(self, '_carried_import', None) else None
        try:
            messages = self.agent.store.load(self.session_id)['messages']
        except Exception:  # noqa: BLE001 - nothing to carry is still a valid switch
            messages = []
        preview, count = carry_preview(messages, origin_session=self.session_id, previous_model=self.model,
                                       window=profile.context_window)
        if preview is None and carried is not None:
            preview, count = carried, carried.selected_count
        switch = ModelSwitch(path, profile, self.model, self.session_id, preview, self.state.transcript, count)
        self.exit_with_draft(result={'model_switch': switch, 'project': self.project, 'draft': self.editor.text})
        return True

    # ------------------------------------------------------------------ provider setup

    def models_key_dialog(self, provider, then=None):
        """Hidden key input for NVIDIA, OpenAI or a person's server; live check where the provider allows it."""
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea, Label
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from . import keystore
        from .model_catalog import NVIDIA_URL, openai_url, load_servers
        if self.models_host is not None:
            return
        if provider == 'nvidia':
            slot, url, title = keystore.NVIDIA, NVIDIA_URL, 'Ключ NVIDIA NIM'
            about = 'Ключ nvapi-… с build.nvidia.com (бесплатный уровень).'
        elif provider == 'openai':
            slot, url, title = keystore.OPENAI, openai_url(), 'Настроить OpenAI'
            about = 'Ключ sk-… с platform.openai.com → API keys. Проверю его, получив список моделей.'
        else:
            server = next((s for s in load_servers() if 'custom:' + s.slug == provider), None)
            if server is None or not server.key_env:
                return
            slot, url, title = keystore.slot_for_env(server.key_env), server.base_url, 'Ключ · ' + server.title
            about = 'Ключ вашего сервера ' + server.base_url + '.'
        where = keystore.where_text(slot)
        state = 'Ключ сейчас: ' + ('есть' if keystore.has_key(slot) else 'нет') + '.'
        field = TextArea(multiline=False, password=True, height=1, prompt='Ключ: ')
        self.models_key_field = field
        status = {'text': ''}
        info = Window(FormattedTextControl(lambda: [('', status['text'])]), height=2, wrap_lines=True)
        busy = {'on': False}

        def back():
            field.text = ''
            self.open_model_picker()

        def check():
            if busy['on'] or self.picker is not modal:
                return
            key = field.text.strip()
            if not keystore.valid_key(key):
                status['text'] = 'Вставьте ключ целиком: без пробелов и переносов строки.'
                self.app.invalidate(); return
            busy['on'] = True
            status['text'] = 'Проверяю…' if provider != 'nvidia' else 'Сохраняю…'
            self.app.invalidate()

            def work():
                from .model_catalog import fetch_models, save_cache, CatalogError
                error, models = '', None
                if provider != 'nvidia':      # NVIDIA checks the key on the first request; its list is public
                    try:
                        models = fetch_models(url, key, chat_only=provider == 'openai')
                    except CatalogError as exc:
                        error = str(exc)
                saved = ''
                if not error:
                    saved = keystore.remember(slot, key)
                    if models is not None:
                        save_cache(self._models_state_dir(), provider, url, models)

                def done():
                    busy['on'] = False
                    if self.picker is not modal:
                        return
                    if error:
                        status['text'] = 'Не получилось: ' + error
                        self.app.invalidate(); return
                    field.text = ''
                    message = ('Ключ сохранён ' + saved if saved else 'Сохранить ключ не удалось: он действует только до выхода') + '.'
                    if models is not None:
                        message += ' Моделей на сервере: ' + str(len(models)) + '.'
                    self.open_model_picker(notice=message)
                    if then is not None:
                        self._models_select(then)
                self._dispatch(done)
            threading.Thread(target=work, daemon=True).start()
        field.buffer.accept_handler = lambda _: check() or True
        body = HSplit([Label(about + '\nВвод скрыт. Ключ хранится ' + where + '; в профиль, журнал, диалог и память он не попадает.\n' + state),
                       field, info])
        modal = dialog(title=title, body=body, buttons=[button('Проверить и сохранить' if provider != 'nvidia' else 'Сохранить', handler=check),
                                                         button('Назад', handler=back)], with_background=False, preferred_width=84)
        self.picker = modal
        self._picker_floats = modal
        self.app.layout.focus(field)
        self.app.invalidate()

    def models_server_dialog(self):
        from .tui import button, dialog
        from prompt_toolkit.widgets import TextArea, Label
        from prompt_toolkit.layout import HSplit, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        if self.models_host is not None:
            return
        name = TextArea(multiline=False, height=1, prompt='Название: ')
        url = TextArea(multiline=False, height=1, prompt='Адрес:    ')
        key = TextArea(multiline=False, height=1, password=True, prompt='Ключ:     ')
        self.models_server_fields = (name, url, key)
        status = {'text': 'Ключ необязателен: пустое поле — сервер без ключа.'}
        info = Window(FormattedTextControl(lambda: [('', status['text'])]), height=2, wrap_lines=True)
        busy = {'on': False}

        def back():
            key.text = ''
            self.open_model_picker()

        def check():
            if busy['on'] or self.picker is not modal:
                return
            from .model_catalog import check_base_url, CatalogError
            from . import keystore
            secret = key.text.strip()
            try:
                address = check_base_url(url.text, bool(secret))
            except CatalogError as exc:
                status['text'] = str(exc); self.app.invalidate(); return
            if secret and not keystore.valid_key(secret):
                status['text'] = 'Ключ: без пробелов, кириллицы и переносов строки.'; self.app.invalidate(); return
            busy['on'] = True
            status['text'] = 'Проверяю ' + address + '/models …'
            self.app.invalidate()
            title = name.text

            def work():
                from .model_catalog import fetch_models, save_cache, add_server, CatalogError
                error, models, server, saved = '', None, None, ''
                try:
                    models = fetch_models(address, secret)
                    server = add_server(title, address, bool(secret))
                    if secret:
                        saved = keystore.remember(keystore.slot_for_env(server.key_env), secret)
                    save_cache(self._models_state_dir(), 'custom:' + server.slug, server.base_url, models)
                except CatalogError as exc:
                    error = str(exc)
                except (OSError, ValueError):
                    error = 'Не удалось записать настройки сервера.'

                def done():
                    busy['on'] = False
                    if self.picker is not modal:
                        return
                    if error:
                        status['text'] = 'Не получилось: ' + error
                        self.app.invalidate(); return
                    key.text = ''
                    message = 'Сервер «' + server.title + '» добавлен, моделей: ' + str(len(models)) + '.'
                    if secret:
                        message += ' Ключ сохранён ' + (saved or '— нет, только до выхода') + '.'
                    self.open_model_picker(query='', notice=message)
                    first = next((r for r in self.models_rows if r.provider == 'custom:' + server.slug and r.kind == 'model'), None)
                    if first is not None:
                        self._models_select(first)
                self._dispatch(done)
            threading.Thread(target=work, daemon=True).start()
        for item in (name, url, key):
            item.buffer.accept_handler = lambda _: check() or True
        body = HSplit([Label('Свой сервер с OpenAI-совместимым API (vLLM, SGLang, Ollama, LM Studio, прокси).\n'
                             'Адрес — до /v1 включительно, например http://127.0.0.1:8000/v1. Проверю его, получив список моделей.'),
                       name, url, key, info])
        modal = dialog(title='Свой сервер', body=body, buttons=[button('Проверить и добавить', handler=check),
                                                                 button('Назад', handler=back)], with_background=False, preferred_width=84)
        self.picker = modal
        self._picker_floats = modal
        self.app.layout.focus(url)
        self.app.invalidate()

    def _models_select(self, row):
        if not self._models_open():
            return
        for i, candidate in enumerate(self.models_rows):
            if candidate.kind == row.kind and candidate.provider == row.provider and candidate.text == row.text:
                self.models_index = i
                break
        self.app.invalidate()

    # ------------------------------------------------------------------ lists from the providers

    def _models_refresh_stale(self):
        from .model_catalog import providers, load_cache, cached, stale
        cache = load_cache(self._models_state_dir())
        for provider in providers():
            if provider.key == 'nvidia' or not self.models_keys.get(provider.key):
                continue
            if stale(cached(cache, provider)):
                self._models_refresh(provider.key)

    def _models_refresh(self, provider_key, force=False):
        from .model_catalog import providers
        from . import keystore
        provider = next((p for p in providers() if p.key == provider_key), None)
        if provider is None:
            return
        running = getattr(self, '_models_fetching', set())
        self._models_fetching = running
        if provider_key in running:
            return
        running.add(provider_key)
        if force:
            self.models_message = 'Обновляю список ' + provider.title + '…'
            self.app.invalidate()

        def work():
            from .model_catalog import fetch_models, save_cache, CatalogError
            slot = keystore.slot_for_env(provider.key_env) if provider.key_env else None
            key = (os.environ.get(provider.key_env, '').strip() or (keystore.stored_key(slot) if slot else '')) if provider.key_env else ''
            message = ''
            try:
                models = fetch_models(provider.base_url, key, chat_only=provider.key == 'openai')
                save_cache(self._models_state_dir(), provider.key, provider.base_url, models)
                if force:
                    message = provider.title + ': моделей ' + str(len(models)) + '.'
            except CatalogError as exc:
                message = provider.title + ': список не обновлён — ' + str(exc)

            def done():
                running.discard(provider_key)
                self._models_rebuild(notice=message if message else None)
            self._dispatch(done)
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ after a switch

    def models_after_switch(self):
        """In the new session: the old transcript back on screen and one line naming the switch."""
        view = getattr(self.args, '_model_switch_view', None)
        if not isinstance(view, dict):
            return False
        self.args._model_switch_view = None
        transcript = view.get('transcript') or ''
        if transcript:
            self.state.transcript = transcript[-160000:]
        self._carried_import = self.pending_import
        line = view.get('line') or ''
        detail = ('контекст уйдёт модели со следующей задачей · прежняя сессия сохранена'
                  if self.pending_import is not None else 'прежняя сессия сохранена')
        announce = getattr(self, 'announce', None)
        if not (callable(announce) and announce('model', line, detail)):
            self.notice('⇄ Модель: ' + line + ' · ' + detail)
        self._refresh_transcript()
        return True
