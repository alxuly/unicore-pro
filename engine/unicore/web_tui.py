""
import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

from .tui import FullScreenTerminal
from .web_shell import _safe, hub

KEYS = {'enter': '\r', 'escape': '\x1b', 'tab': '\t', 'shift-tab': '\x1b[Z', 'up': '\x1b[A', 'down': '\x1b[B',
        'left': '\x1b[D', 'right': '\x1b[C', 'pageup': '\x1b[5~', 'pagedown': '\x1b[6~', 'home': '\x1b[H',
        'end': '\x1b[F', 'space': ' ', 'backspace': '\x7f', 'f1': '\x1bOP', 'f2': '\x1bOQ', 'f3': '\x1bOR',
        'f4': '\x1bOS', 'f5': '\x1b[15~', 'f6': '\x1b[17~', 'f7': '\x1b[18~', 'f8': '\x1b[19~', 'f9': '\x1b[20~',
        'f10': '\x1b[21~', 'c-c': '\x03', 'c-o': '\x0f', 'c-t': '\x14', 'c-b': '\x02'}

COLUMNS, ROWS = 150, 48           # the size the interface lays itself out for (dialogs, wrapping)

# Dialogs re-wrap their bodies (word_wrap, auto_scrollbars): a list or a button may reach the tree as its bare
# Window. Every list and button made while the app runs is remembered by its control, so the tree finds it again.
import weakref
_OWNERS = weakref.WeakValueDictionary()


def _remember_widgets():
    from prompt_toolkit.widgets import Button
    from prompt_toolkit.widgets.base import _DialogList
    for cls in (Button, _DialogList):
        if getattr(cls.__init__, '_web_remembers', False):
            continue
        original = cls.__init__

        def init(self, *args, __original=original, **kwargs):
            __original(self, *args, **kwargs)
            control = getattr(self, 'control', None)
            if control is not None:
                _OWNERS[id(control)] = self
        init._web_remembers = True
        cls.__init__ = init


_remember_widgets()


def _owner(control):
    owner = _OWNERS.get(id(control))
    return owner if owner is not None and getattr(owner, 'control', None) is control else None


def _screen():
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output import DummyOutput

    class Screen(DummyOutput):
        def get_size(self):
            return Size(rows=ROWS, columns=COLUMNS)

        def get_default_color_depth(self):
            from prompt_toolkit.output import ColorDepth
            return ColorDepth.DEPTH_24_BIT
    return Screen()


# ------------------------------------------------------------------ the open window as a tree

def _text(value):
    from prompt_toolkit.formatted_text import to_formatted_text
    try:
        if callable(value):
            value = value()
        return [(str(item[0]), str(item[1]), *item[2:3]) for item in to_formatted_text(value)]
    except Exception:  # noqa: BLE001 - a fragment that cannot be read is left out
        return []


def _style(style):
    """'class:dialog.hint bold' → short tags the window maps to its own colours."""
    tags = []
    for word in style.replace(',', ' ').split():
        word = word.lower()
        if word.startswith('class:'):
            for name in word[6:].split(','):
                for part in name.split('.'):
                    if part in ('hint', 'dim', 'muted', 'note', 'faint', 'comment'):
                        tags.append('dim')
                    elif part in ('accent', 'title', 'selected', 'focused', 'brand', 'link', 'current', 'key'):
                        tags.append('accent')
                    elif part in ('error', 'bad', 'fail', 'failed', 'warning', 'danger', 'red', 'deny'):
                        tags.append('bad')
                    elif part in ('ok', 'good', 'success', 'green', 'added', 'add'):
                        tags.append('ok')
                    elif part in ('removed', 'del', 'minus'):
                        tags.append('bad')
                    elif part in ('heading', 'head', 'header', 'label'):
                        tags.append('strong')
                    elif part in ('code', 'mono', 'path'):
                        tags.append('mono')
        elif word in ('bold', 'b'):
            tags.append('strong')
        elif word in ('italic', 'i'):
            tags.append('em')
        elif word in ('underline', 'u'):
            tags.append('u')
        elif word == 'reverse':
            tags.append('accent')
    return ' '.join(sorted(set(tags)))


class Tree:
    """One reading of a window: the JSON and the widgets behind its ids."""

    def __init__(self):
        self.widgets = {}
        self.counter = 0
        self.known = {}

    def ident(self, widget, kind):
        if kind == 'f':                       # one handler for a whole clickable line: one id
            found = self.known.get(id(widget))
            if found is not None:
                return found
        self.counter += 1
        key = '%s%d' % (kind, self.counter)
        self.widgets[key] = widget
        if kind == 'f':
            self.known[id(widget)] = key
        return key

    def fragments(self, value):
        out = []
        for item in _text(value):
            style, text = item[0], item[1]
            if '[SetCursorPosition]' in style or '[ZeroWidthEscape]' in style:
                continue
            piece = {'t': text}
            tag = _style(style)
            if tag:
                piece['s'] = tag
            if len(item) > 2 and callable(item[2]):
                piece['click'] = self.ident(item[2], 'f')
            if not text:
                continue
            if out and out[-1].get('s') == piece.get('s') and out[-1].get('click') == piece.get('click'):
                out[-1]['t'] += text
            else:
                out.append(piece)
        return out

    def node(self, container, depth=0, skip=None):
        from prompt_toolkit.filters import to_filter
        from prompt_toolkit.layout import (ConditionalContainer, DynamicContainer, FloatContainer, HSplit, VSplit,
                                           Window)
        from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
        from prompt_toolkit.widgets import Box, Button, CheckboxList, Dialog, Frame, Label, RadioList, Shadow, TextArea
        from prompt_toolkit.widgets.base import _DialogList
        if container is None or depth > 60 or (skip is not None and container in skip):
            return None
        if isinstance(container, Dialog):
            body = self.node(container.body, depth + 1)
            buttons = []
            self._buttons(container.__pt_container__(), buttons, {id(container.body)}, depth + 1)
            return {'type': 'dialog', 'title': ''.join(p['t'] for p in self.fragments(container.title)).strip(),
                    'body': body, 'buttons': buttons}
        if isinstance(container, Button):
            label = ''.join(p['t'] for p in self.fragments(container.text)).strip()
            return {'type': 'button', 'id': self.ident(container, 'b'), 'text': label}
        if isinstance(container, _DialogList):
            values = []
            for value, label in container.values:
                values.append({'key': str(len(values)), 'label': self.fragments(label)})
            multiple = isinstance(container, CheckboxList) or getattr(container, 'multiple_selection', False)
            ident = self.ident(container, 'l')
            if multiple:
                chosen = [str(i) for i, (value, _) in enumerate(container.values) if value in container.current_values]
                return {'type': 'checks', 'id': ident, 'values': values, 'chosen': chosen,
                        'cursor': str(getattr(container, '_selected_index', 0))}
            current = next((str(i) for i, (value, _) in enumerate(container.values) if value == container.current_value), None)
            return {'type': 'list', 'id': ident, 'values': values, 'chosen': current,
                    'cursor': str(getattr(container, '_selected_index', 0))}
        if isinstance(container, TextArea):
            read_only = to_filter(container.read_only)()
            if read_only:
                return {'type': 'pre', 'text': container.text[:200000]}
            prompt = ''.join(p['t'] for p in self.fragments(getattr(container, 'prompt', '') or '')).strip().rstrip(':')
            return {'type': 'input', 'id': self.ident(container, 'i'), 'text': container.text, 'placeholder': prompt,
                    'multiline': bool(to_filter(container.buffer.multiline)()),
                    'password': bool(to_filter(getattr(container.control, 'password', False))()) if hasattr(container, 'control') else False}
        if isinstance(container, Label):
            parts = self.fragments(container.text)
            return {'type': 'text', 'parts': parts} if parts else None
        if isinstance(container, Frame):
            title = ''.join(p['t'] for p in self.fragments(container.title)).strip()
            inner = self.node(container.body, depth + 1)
            return {'type': 'frame', 'title': title, 'body': inner} if title else inner
        if isinstance(container, (Box, )):
            return self.node(container.body, depth + 1)
        if isinstance(container, Shadow):
            return self.node(container.__pt_container__(), depth + 1)
        if isinstance(container, ConditionalContainer):
            try:
                shown = container.filter()
            except Exception:  # noqa: BLE001
                shown = True
            return self.node(container.content if shown else container.alternative_content, depth + 1)
        if isinstance(container, DynamicContainer):
            try:
                return self.node(container.get_container(), depth + 1)
            except Exception:  # noqa: BLE001
                return None
        if isinstance(container, FloatContainer):
            items = [self.node(container.content, depth + 1)] + [self.node(f.content, depth + 1) for f in container.floats]
            return self._group('col', items)
        if isinstance(container, (HSplit, VSplit)):
            kind = 'col' if isinstance(container, HSplit) else 'row'
            return self._group(kind, [self.node(child, depth + 1) for child in container.children])
        if isinstance(container, Window):
            content = container.content
            owner = _owner(content)
            if owner is not None and owner is not container:
                return self.node(owner, depth + 1)
            if isinstance(content, FormattedTextControl):
                parts = self.fragments(content.text)
                if not any(p['t'].strip() for p in parts):
                    return None
                return {'type': 'text', 'parts': parts}
            if isinstance(content, BufferControl):
                buffer = content.buffer
                if buffer.read_only():
                    return {'type': 'pre', 'text': buffer.text[:200000]}
                return {'type': 'input', 'id': self.ident(buffer, 'i'), 'text': buffer.text,
                        'multiline': bool(buffer.multiline())}
            return None
        if hasattr(container, '__pt_container__'):
            return self.node(container.__pt_container__(), depth + 1)
        if hasattr(container, 'get_children'):
            return self._group('col', [self.node(child, depth + 1) for child in container.get_children()])
        return None

    def _group(self, kind, items):
        items = [item for item in items if item]
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return {'type': kind, 'items': items}

    def _buttons(self, container, out, stop, depth):
        from prompt_toolkit.widgets import Button
        if container is None or depth > 60 or id(container) in stop:
            return
        from prompt_toolkit.layout import Window
        if isinstance(container, Window):
            owner = _owner(container.content)
            if isinstance(owner, Button):
                container = owner
        if isinstance(container, Button):
            out.append({'type': 'button', 'id': self.ident(container, 'b'),
                        'text': ''.join(p['t'] for p in self.fragments(container.text)).strip()})
            return
        children = []
        if hasattr(container, 'get_children'):
            try:
                children = container.get_children()
            except Exception:  # noqa: BLE001
                children = []
        elif hasattr(container, '__pt_container__'):
            children = [container.__pt_container__()]
        for child in children:
            self._buttons(child, out, stop, depth + 1)


# Commands of the terminal that have nothing to act on in a window (the window says why instead of opening them)
WINDOW_ONLY = {'/editor': 'В окне поле ввода и есть редактор: большой текст пишется прямо в нём',
               '/quit': 'Закройте окно приложения — сессия сохранится'}


def serialize(widget):
    tree = Tree()
    return tree.node(widget), tree


# ------------------------------------------------------------------ the interface

class WebTUI(FullScreenTerminal):
    """FullScreenTerminal that draws into the app window (see the module text)."""

    def __init__(self, agent, terminal, mode_tools, args, **kwargs):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        self._web_pipe_cm = create_pipe_input()
        self._web_pipe = self._web_pipe_cm.__enter__()
        self._web_tree = None
        self._web_shown = None
        self._web_approval = None
        self._web_rows = []
        self._web_selections = {}
        self._web_busy = None
        self._web_misc = None
        self.web = hub(int(getattr(args, 'serve', 0) or 0))
        with create_app_session(input=self._web_pipe, output=_screen()):
            super().__init__(agent, terminal, mode_tools, args, **kwargs)

    # ---------------------------------------------------- what the terminal would draw
    def notice(self, text):
        if not self.off_loop():
            self.web.broadcast({'type': 'notice', 'text': str(text)})
        return super().notice(text)

    def _toast(self, text, seconds=2.5):
        self.web.broadcast({'type': 'toast', 'text': str(text), 'seconds': seconds})
        return super()._toast(text, seconds)

    def copy_text(self, text, what):
        self.web.broadcast({'type': 'clipboard', 'text': str(text), 'what': str(what)})
        self._toast('Скопировано: ' + str(what), 2)
        return True

    def event(self, kind, payload):
        data = dict(payload) if isinstance(payload, dict) else {'value': payload}
        extra = {}
        try:
            from .tool_labels import intent_line, result_mark
            if kind == 'tool_intent':
                line = intent_line(data.get('name'), data.get('arguments') or {})
                extra['label'], extra['short'] = (line if isinstance(line, tuple) else (str(line), str(line)))[:2]
                extra['diff'] = file_diff(self.project, data.get('name'), data.get('arguments') or {})
            elif kind == 'tool_result':
                extra['mark'] = result_mark(data.get('result')).strip()
                if isinstance(data.get('result'), str) and len(data['result']) > 60000:
                    data['result'] = data['result'][:60000] + '\n… (обрезано для окна)'
        except Exception:  # noqa: BLE001 - labels are a convenience
            pass
        self.web.broadcast({'type': 'agent', 'kind': kind, 'payload': data, **extra})
        return super().event(kind, payload)

    def _show_approval(self, request):
        super()._show_approval(request)
        if self.pending is not request:
            return
        ident = secrets.token_hex(6)
        request['web_id'] = ident
        self._web_approval = request
        try:
            arguments = json.loads(request.get('preview') or '{}')
        except ValueError:
            arguments = {}
        summary = ''
        try:
            from .tool_labels import approval_summary
            summary = approval_summary(request.get('name'), request.get('preview') or '')
        except Exception:  # noqa: BLE001
            pass
        name = request.get('name')
        self.web.broadcast({'type': 'approval', 'id': ident, 'name': name, 'summary': summary, 'arguments': _safe(arguments),
                            'diff': file_diff(self.project, name, arguments),
                            'session_choice': name in ('write_file', 'edit_file', 'multi_edit', 'run_command', 'start_command')})

    def answer(self, allowed):
        request = self.pending
        super().answer(allowed)
        if request is not None and request.get('web_id'):
            self.web.broadcast({'type': 'approval.closed', 'id': request['web_id'], 'allowed': bool(request.get('allowed'))})
            if self._web_approval is request:
                self._web_approval = None

    def _work(self, prompt, *args, **kwargs):
        shown = self.__dict__.get('_web_shown_text') or prompt
        self.__dict__.pop('_web_shown_text', None)
        self.web.broadcast({'type': 'turn', 'phase': 'start', 'text': shown})
        error = None
        try:
            return super()._work(prompt, *args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - reported, then as the terminal does
            error = str(exc) or type(exc).__name__
            raise
        finally:
            self.web.broadcast({'type': 'turn', 'phase': 'end', 'error': error})
            self._web_push_state()

    def run(self):
        self.web.attach(self)
        stop = threading.Event()
        watcher = threading.Thread(target=self._web_watch, args=(stop,), name='unicore-web-watch', daemon=True)
        watcher.start()
        try:
            return super().run()
        finally:
            stop.set()
            self.web.detach(self)
            self.web.broadcast({'type': 'dialog', 'tree': None})
            try:
                self._web_pipe_cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    def _web_watch(self, stop):
        """Five times a second: the open window, the state and the background row, sent when they change."""
        while not stop.wait(0.2):
            if self.web.closed.is_set():
                self._dispatch(lambda: self.exit_with_draft(result=0))
                return
            self._dispatch(self._web_scan)

    def _web_scan(self):
        picker = self.picker if self.pending is None else None
        if picker is None:
            tree, widgets = None, {}
        else:
            try:
                tree, held = serialize(picker)
                widgets = held.widgets
            except Exception as exc:  # noqa: BLE001 - a window the bridge cannot read: say so, keep running
                tree, widgets = {'type': 'text', 'parts': [{'t': 'Это окно не читается в приложении: ' + str(exc)}]}, {}
        digest = hashlib.sha1(json.dumps(tree, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()
        self._web_widgets = widgets
        if digest != self._web_shown:
            self._web_shown = digest
            self.web.broadcast({'type': 'dialog', 'tree': tree})
        # What the terminal puts into its input — a queued message taken back to edit, the text of a rewound
        # message, a restored draft — goes into the window's input (the terminal's own input is not on screen here).
        try:
            text = self.editor.text
            if text and picker is None and not self.state.busy:
                self.editor.text = ''
                self.web.broadcast({'type': 'draft', 'text': text})
            elif text and self.state.busy and self.__dict__.pop('_web_draft_out', False):
                self.editor.text = ''
                self.web.broadcast({'type': 'draft', 'text': text})
        except Exception:  # noqa: BLE001
            pass
        self._web_push_state(quiet=True)

    def _web_push_state(self, quiet=False):
        state = self.web_state()
        digest = json.dumps(state, sort_keys=True, default=str)
        if quiet and digest == self._web_misc:
            return
        self._web_misc = digest
        self.web.broadcast({'type': 'state', 'state': state})

    def web_finish(self, result):
        self._dispatch(lambda: self.exit_with_draft(result=result))

    # ---------------------------------------------------- state for the window
    def web_state(self):
        ladder = getattr(self.terminal, 'permissions', None)
        try:
            from .context_meter import reading
            meter = reading(self.agent) if self.agent is not None else {}
        except Exception:  # noqa: BLE001
            meter = {}
        try:
            from .model_speed import last
            speed = last().get('generation')
        except Exception:  # noqa: BLE001
            speed = None
        background = []
        try:
            from . import background_ui
            for index, (kind, value, label) in enumerate(background_ui.items(self)):
                background.append({'index': index, 'kind': kind, 'label': label,
                                   'status': getattr(value, 'status', 'running') if value is not None else 'running'})
        except Exception:  # noqa: BLE001
            pass
        chip = ''
        try:
            from .model_state_ui import chip as model_chip
            chip = ''.join(part[1] for part in model_chip(self)).strip()
        except Exception:  # noqa: BLE001
            chip = ''
        profile = getattr(getattr(self.agent, 'provider', None), 'profile', None)
        live = getattr(self, '_live_step', None)
        try:
            from . import extreme, rage, secure, secure_pro
            boost = {'extreme': extreme.is_on(), 'secure': secure.is_on(), 'secure_pro': secure_pro.is_on(), 'rage': rage.setting(),
                     'ragegoal': rage.badge(self) if rage.goal(self) else ''}
        except Exception:  # noqa: BLE001
            boost = {}
        # 4.12 parity with the terminal: the queue with its marks, the plan row, the phase, a running command's
        # output, «Развернуть» — what the terminal draws around the dialogue, the window gets as state
        try:
            from . import message_queue
            queued = [{'text': str(item)[:2000], 'asap': bool(getattr(item, 'asap', False))} for item in message_queue.items(self)]
        except Exception:  # noqa: BLE001
            queued = []
        plan = [{'status': status, 'text': text} for status, text in (getattr(self, 'plan', None) or [])] if self.plan_visible() else []
        running = None
        if live and live.get('tail') is not None and self.pending is None:
            try:
                entry = self.__dict__.get('_intents', {}).get(live['id'])
                started = entry[4] if entry is not None and len(entry) >= 5 else None
                running = {'lines': live['tail'].lines(14, 400), 'total': live['tail'].total(),
                           'elapsed': int(time.monotonic() - started) if started else 0}
            except Exception:  # noqa: BLE001
                running = None
        return {'attached': True, 'connected': self.agent is not None, 'model': self.model,
                'base_url': getattr(profile, 'base_url', ''), 'project': str(self.project),
                'project_name': os.path.basename(str(self.project).rstrip('/\\')) or str(self.project),
                'session_id': self.session_id, 'busy': bool(self.state.busy),
                'queued': queued, 'plan': plan, 'phase': str(getattr(self.ui, 'phase', '') or ''), 'running': running,
                'expanded': bool(self.__dict__.get('_expanded')), 'permission': getattr(ladder, 'mode', 'default'),
                'work': getattr(self.modes, 'mode', 'single'), 'ultra': bool(getattr(self.modes, 'ultra', False)),
                'context': meter, 'speed': speed, 'approvals': [self._web_approval['web_id']] if self._web_approval else [],
                'background': background, 'model_chip': chip, 'live_step': bool(live),
                'workflow': _workflow_head(self),
                'dialog': self.picker is not None, 'version': _version(), **boost, **self.web.remote_state()}

    # ---------------------------------------------------- requests of the window
    def _web_ready(self):
        started = getattr(self, '_started', None)
        if started is not None and not started.wait(30):
            raise ValueError('[unicore] ещё запускается')

    def web_get(self, path, query):
        self._web_ready()
        if path == '/api/history':
            return {'messages': history(self.agent, self.session_id)}
        if path == '/api/sessions':
            return {'sessions': self._web_sessions((query.get('q') or [''])[0])}
        if path == '/api/projects':
            return {'projects': self._web_projects()}
        if path == '/api/models':
            return {'rows': self._web_models()}
        if path == '/api/commands':
            return {'commands': commands_list(self)}
        if path == '/api/host':
            return self._web_host().view(full=True)
        if path == '/api/learning':
            return self._web_learning()
        if path == '/api/settings':
            return self._web_settings()
        if path == '/api/files':
            return {'files': self._web_files((query.get('q') or [''])[0])}
        if path == '/api/portrait':
            return self._web_portrait()
        if path == '/api/workflow':
            return self._web_on_ui(self._web_workflow)
        if path == '/api/workflow/agent':
            ident = (query.get('id') or [''])[0]
            return self._web_on_ui(lambda: self._web_agent(ident))
        if path == '/api/vision':
            from .images import vision_supported
            supported, reason = vision_supported(getattr(self, 'model', ''), getattr(self, 'config_path', None))
            return {'supported': bool(supported), 'reason': reason or '', 'model': getattr(self, 'model', '')}
        if path == '/api/sync/manifest':
            from . import sync
            state = self._web_sync_state()
            if (query.get('brief') or [''])[0]:
                return {'device': sync.device(state)}
            return sync.manifest(state)
        if path == '/api/sync/peers':
            from . import sync
            state = self._web_sync_state()
            return {'device': sync.device(state), 'peers': sync.public_peers(state)}
        if path == '/api/dialog':
            done = threading.Event()
            self._dispatch(lambda: (self._web_scan(), done.set()))
            done.wait(2)
            return {'ok': True}
        raise KeyError(path)

    def web_post(self, path, data):
        self._web_ready()
        if path == '/api/send':
            return self._web_send(str(data.get('text') or ''), data.get('attachments'), data.get('as_files') is True)
        if path == '/api/file/save':
            from . import attachments
            if getattr(self.web, 'remote', False):
                raise ValueError('Сохранить на этот компьютер можно только в его собственном окне.')
            return {'ok': True, 'path': attachments.save_copy(self.project, str(data.get('path') or ''), str(data.get('dest') or ''))}
        if path.startswith('/api/sync/'):
            return self._web_sync(path, data)
        if path == '/api/stop':
            self._dispatch(self.cancel)
            return {'ok': True}
        if path == '/api/approve':
            request = self._web_approval
            if request is None or request.get('web_id') != str(data.get('id')):
                raise ValueError('Вопрос уже закрыт')
            allow, always = bool(data.get('allow')), bool(data.get('always'))

            def decide():
                if self.pending is not request:
                    return
                request['rendered'] = True          # the window showed it (the terminal checks its own screen)
                if allow and always:
                    ladder = getattr(self.terminal, 'permissions', None)
                    try:
                        arguments = json.loads(request.get('preview') or '{}')
                        said = ladder.allow_for_session(request.get('name'), arguments) if ladder is not None else ''
                        if said:
                            self.notice('Разрешено до конца сессии: ' + said)
                    except Exception:  # noqa: BLE001
                        pass
                self.answer(allow)
            self._dispatch(decide)
            return {'ok': True}
        if path == '/api/ui':
            return self._web_ui(data)
        if path == '/api/queue':
            return self._web_queue(str(data.get('action') or ''), int(data.get('index', -1)))
        if path == '/api/host':
            return self._web_host().post(data)
        if path == '/api/portrait':
            return self._web_portrait_change(data)
        if path == '/api/settings':
            return self._web_settings_set(data)
        if path == '/api/key':
            key = KEYS.get(str(data.get('key') or '').lower())
            if key is None:
                raise ValueError('Неизвестная клавиша')
            self._web_pipe.send_text(key)
            return {'ok': True}
        if path == '/api/mode':
            return self._web_mode(data)
        if path == '/api/sessions/new':
            return self._web_navigate('new', None)
        if path == '/api/sessions/open':
            return self._web_navigate('resume', str(data.get('id') or ''))
        if path == '/api/projects/open':
            return self._web_open_project(str(data.get('path') or ''))
        if path == '/api/models/use':
            return self._web_use_model(int(data.get('index', -1)))
        if path == '/api/models/remove':
            return self._web_remove_model(int(data.get('index', -1)))
        if path == '/api/models/refresh':
            return self._web_refresh(str(data.get('provider') or ''))
        if path == '/api/models/server':
            from .model_catalog import add_server
            server = add_server(str(data.get('title') or ''), str(data.get('url') or ''), bool(data.get('key')))
            if data.get('key') and server.key_env:
                from . import keystore
                keystore.store_key(keystore.slot_for_env(server.key_env), str(data['key']).strip())
            self._web_refresh('custom:' + server.slug)
            return {'ok': True, 'provider': 'custom:' + server.slug}
        if path == '/api/models/key':
            from . import keystore
            slot = keystore.slot_for_env(str(data.get('env') or ''))
            if slot is None:
                raise ValueError('Неизвестный ключ')
            where = keystore.store_key(slot, str(data.get('key') or '').strip())
            if not where:
                raise ValueError('Ключ не сохранён (проверьте, что он вставлен целиком)')
            keystore.load_into_env(slot.env)
            return {'ok': True, 'where': where}
        if path == '/api/background/open':
            index = int(data.get('index', -1))

            def open_row():
                from . import background_ui
                rows = background_ui.items(self)
                if 0 <= index < len(rows):
                    kind, value, _ = rows[index]
                    if kind == 'workflow':
                        background_ui.open_workflow(self)
                    else:
                        background_ui.open_job(self, value)
            self._dispatch(open_row)
            return {'ok': True}
        if path == '/api/live/background':
            def detach():
                from . import live_steps
                live_steps.to_background(self)
            self._dispatch(detach)
            return {'ok': True}
        if path == '/api/model-state':
            def open_state():
                from .model_state_ui import open_window
                open_window(self)
            self._dispatch(open_state)
            return {'ok': True}
        raise KeyError(path)

    def _web_on_ui(self, function, wait=3.0):
        """Read the interface's own state on its thread (the lanes and executors change there)."""
        done, result = threading.Event(), {}

        def go():
            try:
                result['value'] = function()
            except Exception as exc:  # noqa: BLE001
                result['error'] = exc
            finally:
                done.set()
        self._dispatch(go)
        if not done.wait(wait):
            raise ValueError('Окно занято, повторите')
        if 'error' in result:
            raise result['error']
        return result['value']

    def _web_workflow(self):
        """The Workflow panel of unicore pro and the phone: every executor of this turn, what it does now."""
        from . import agents_ui
        from .background_ui import _workflow
        flow = _workflow(self)
        if flow is None:
            return {'active': False, 'head': '', 'lanes': []}
        head, lanes = flow
        now = time.monotonic()
        rows = []
        for ident, lane in lanes:
            seen = agents_ui.history(self, ident)
            child = (getattr(self.state, 'children', {}) or {}).get(ident) or {}
            rows.append({'id': ident, 'number': lane.get('number'), 'role': lane.get('role'),
                         'role_label': agents_ui._role(lane).split(' ', 1)[-1], 'lane': lane.get('lane') or '',
                         'tone': lane.get('tone'), 'state': lane.get('state'), 'status': agents_ui.status(self, ident, lane),
                         'steps': seen['count'], 'seconds': round((lane.get('ended') or now) - lane.get('started', now), 1),
                         'goal': ' '.join(str(child.get('goal') or '').split())[:600], 'who': child.get('who') or ''})
        running = sum(row['tone'] == 'run' for row in rows)
        return {'active': True, 'running': running, 'head': head, 'lanes': rows}

    def _web_agent(self, ident):
        """One executor: its steps (✓ ✗ ◐), what runs now and its report."""
        from . import agents_ui
        lanes = dict(agents_ui.board(self))
        if ident not in lanes:
            raise ValueError('Исполнитель уже не в этой задаче')
        self.__dict__.setdefault('_agent_reads', {}).pop(ident, None)     # fresh: the panel polls about once a second
        seen = agents_ui.history(self, ident)
        lane = lanes[ident]
        return {'id': ident, 'status': agents_ui.status(self, ident, lane), 'tone': lane.get('tone'),
                'steps': [{'mark': mark, 'text': text} for mark, text in seen['steps']], 'count': seen['count'],
                'running': seen['running'], 'report': seen['report'][:20000]}

    def web_attach(self, name, batch, body):
        from . import attachments
        return attachments.save(self.project, name, body, batch)

    def _web_send(self, text, attached=None, as_files=False):
        text = text.strip()
        images = []
        if attached:
            from . import attachments
            from .images import ImageError, load, MAX_IMAGES
            items = []
            for item in attached if isinstance(attached, list) else []:
                if not isinstance(item, dict) or not item.get('path'):
                    continue
                path = attachments.resolve_inside(self.project, str(item['path']))
                if not path.is_file():
                    raise ValueError('Вложение пропало: ' + str(item['path']))
                items.append({'path': path.relative_to(Path(self.project).resolve()).as_posix(), 'image': bool(item.get('image'))})
            if not as_files:
                for item in [entry for entry in items if entry['image']][:MAX_IMAGES]:
                    try:
                        images.append(load(attachments.resolve_inside(self.project, item['path'])))
                    except ImageError as exc:
                        raise ValueError(str(exc)) from None
                if len([entry for entry in items if entry['image']]) > MAX_IMAGES:
                    for entry in [entry for entry in items if entry['image']][MAX_IMAGES:]:
                        entry['image'] = False         # beyond four pictures: their paths, the agent opens them
            text = attachments.message_text(text, items, as_files)
        if not text:
            raise ValueError('Пустое сообщение')
        if len(text) > 65536:
            raise ValueError('Слишком длинное сообщение')
        done, result = threading.Event(), {}

        def go():
            try:
                if not text.startswith('/') and self.questions_typed(text):
                    result['ok'] = True        # the open question of the agent got this as the person's own answer
                    return
                if self.picker is not None and not text.startswith('/'):
                    self.close_theme_picker()
                self._web_shown_text = text
                if images:
                    self._images_next = list(images)      # images.for_submit takes them as an explicit /image
                if attached:
                    self._images_attached = True
                result['ok'] = bool(self.submit(text))
                if not self.state.busy:
                    self.__dict__.pop('_web_shown_text', None)
            except Exception as exc:  # noqa: BLE001
                result['error'] = str(exc)
            finally:
                done.set()
        self._dispatch(go)
        done.wait(10)
        if result.get('error'):
            raise ValueError(result['error'])
        return {'ok': result.get('ok', False)}

    def _web_queue(self, action, index):
        """The buttons of a queued message, as in the terminal: edit (back to the input), asap (after the agent's
        current step), now (stop the answer, send at once), remove."""
        from . import message_queue
        done, result = threading.Event(), {}

        def go():
            try:
                if action == 'edit':
                    self._web_draft_out = True
                    result['ok'] = message_queue.edit(self, index)
                elif action == 'asap':
                    result['ok'] = message_queue.asap(self, index)
                elif action == 'now':
                    result['ok'] = message_queue.now(self, index)
                elif action == 'remove':
                    items = message_queue._items(self)
                    result['ok'] = 0 <= index < len(items)
                    if result['ok']:
                        with message_queue._lock:
                            items.pop(index)
                else:
                    result['error'] = 'Неизвестное действие'
            except Exception as exc:  # noqa: BLE001
                result['error'] = str(exc)
            finally:
                done.set()
        self._dispatch(go)
        done.wait(5)
        if result.get('error'):
            raise ValueError(result['error'])
        self._dispatch(self._web_scan)
        return {'ok': bool(result.get('ok'))}

    def clear_viewport(self):
        cleared = super().clear_viewport()
        if cleared is not False:
            self.web.broadcast({'type': 'clear'})          # the window clears its screen too (the history stays)
        return cleared

    def _web_ui(self, data):
        """An action on the open window: press, choose, check, type, click a piece of text, close."""
        action = str(data.get('action') or '')
        ident = str(data.get('id') or '')
        done, result = threading.Event(), {}

        def go():
            from prompt_toolkit.widgets import Button
            from prompt_toolkit.widgets.base import _DialogList
            try:
                widget = getattr(self, '_web_widgets', {}).get(ident)
                if action == 'close':
                    if self.picker is not None:
                        self.close_theme_picker()
                elif widget is None:
                    result['error'] = 'Окно уже изменилось'
                elif action == 'press' and isinstance(widget, Button):
                    try:
                        self.app.layout.focus(widget)
                    except Exception:  # noqa: BLE001
                        pass
                    if widget.handler is not None:
                        widget.handler()
                elif action in ('choose', 'open') and isinstance(widget, _DialogList):
                    index = int(data.get('value'))
                    widget._selected_index = index
                    try:
                        self.app.layout.focus(widget)
                    except Exception:  # noqa: BLE001
                        pass
                    widget._handle_enter()
                    if action == 'open':
                        self._web_pipe.send_text('\r')      # the list's own Enter (many lists act on it)
                elif action == 'checks' and isinstance(widget, _DialogList):
                    wanted = {int(value) for value in data.get('values') or []}
                    widget.current_values = [value for index, (value, _) in enumerate(widget.values) if index in wanted]
                elif action == 'text':
                    from prompt_toolkit.document import Document
                    buffer = getattr(widget, 'buffer', widget)
                    value = str(data.get('text') or '')
                    buffer.set_document(Document(value, len(value)), bypass_readonly=True)
                    try:
                        self.app.layout.focus(widget)
                    except Exception:  # noqa: BLE001
                        pass
                    if data.get('submit'):
                        self._web_pipe.send_text('\r')
                elif action == 'click' and callable(widget):
                    from prompt_toolkit.data_structures import Point
                    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
                    widget(MouseEvent(Point(0, 0), MouseEventType.MOUSE_UP, MouseButton.LEFT, frozenset()))
                else:
                    result['error'] = 'Это действие здесь недоступно'
                self.app.invalidate()
            except Exception as exc:  # noqa: BLE001 - the window hears what went wrong
                result['error'] = str(exc) or type(exc).__name__
            finally:
                done.set()
        self._dispatch(go)
        done.wait(15)
        self._dispatch(self._web_scan)
        if result.get('error'):
            raise ValueError(result['error'])
        return {'ok': True}

    def _web_mode(self, data):
        said = []
        ladder = getattr(self.terminal, 'permissions', None)
        if data.get('permission') and ladder is not None:
            said.append(ladder.select(str(data['permission'])))
        if data.get('work'):
            from .mode_tools import mode_name
            wanted = mode_name(str(data['work']))
            try:
                self.modes.set_mode(wanted)
                said.append('Режим: ' + {'single': 'один агент', 'multi': 'Workflow', 'ultra': 'Pro', 'auto': 'авто'}.get(wanted, wanted))
            except Exception as exc:  # noqa: BLE001
                raise ValueError(str(exc))
        self._dispatch(self.app.invalidate)
        self._web_push_state()
        return {'ok': True, 'notice': ' · '.join(said)}

    # sync with the person's other devices (sync.py)
    def _web_sync_state(self):
        state = self._web_state_dir()
        if state is None:
            raise ValueError('Хранилище сессий ещё не открыто')
        return state

    def _web_sync_busy(self):
        # the open conversation is never replaced under the person's hands (the window holds it in memory)
        return {self.session_id} if self.session_id else set()

    def _web_sync(self, path, data):
        from . import sync
        state = self._web_sync_state()
        if path == '/api/sync/pair':
            return {'peer': sync.pair(state, data.get('address'), data.get('code'), str(data.get('name') or '')),
                    'peers': sync.public_peers(state)}
        if path == '/api/sync/forget':
            return {'ok': sync.forget(state, str(data.get('id') or '')), 'peers': sync.public_peers(state)}
        if path == '/api/sync/plan':
            return sync.remote_plan(state, str(data.get('id') or ''), busy=self._web_sync_busy())
        if path == '/api/sync/run':
            choices = data.get('choices') if isinstance(data.get('choices'), dict) else {}
            default = data.get('default') if data.get('default') in ('copy', 'merge', 'skip') else 'copy'
            report = sync.run(state, str(data.get('id') or ''), choices=choices, default=default,
                              busy=self._web_sync_busy(), memory=data.get('memory') is not False,
                              projects=[str(self.project)] if self.project else [])
            self._web_sync_after(report.get('here') or {})
            return report
        if path == '/api/sync/resolved':
            return sync.accept_resolved(state, data)
        raise KeyError(path)

    def _web_sync_after(self, report):
        if any(report.get(key) for key in ('added', 'replaced', 'copied', 'merged', 'memory', 'skills')):
            self._web_push_state()

    def web_sync_bundle(self, data):
        from . import sync
        ids = [str(i) for i in data.get('ids') or [] if isinstance(i, str)][:5000]
        return sync.bundle(self._web_sync_state(), ids, extras=data.get('extras') is not False)

    def web_sync_import(self, body):
        from . import sync
        ops, payload = sync.unframe(body)
        report = sync.apply(self._web_sync_state(), payload, [op for op in ops if isinstance(op, dict)][:5000],
                            busy=self._web_sync_busy(), projects=[str(self.project)] if self.project else [])
        self._web_sync_after(report)
        return report

    # sessions, projects, models: the same sources as the terminal's windows
    def _web_state_dir(self):
        found = getattr(getattr(self.terminal, 'ui', None), 'state_dir', None)
        if found:
            return Path(found)
        store = getattr(self.agent, 'store', None)
        return Path(store.path).parent if store is not None and getattr(store, 'path', None) is not None else None

    def _web_sessions(self, search=''):
        state = self._web_state_dir()
        if state is None:
            return []
        from .session_catalog import discover_sessions
        page = discover_sessions(state, project=self.project, query=search)
        try:
            from .sessions_picker import titles
            names = titles(state, [row.session_id for row in page.rows])
        except Exception:  # noqa: BLE001
            names = {}
        self._web_selections = {row.session_id: row.selection for row in page.rows}
        return [{'id': row.session_id, 'title': row.label or (names.get(row.session_id) or ('', 0))[0] or ('Сессия ' + row.session_id[:8]),
                 'updated_at': row.updated_at, 'created_at': row.created_at, 'messages': row.messages,
                 'current': row.session_id == self.session_id, 'available': row.selection is not None,
                 'reason': row.reason} for row in page.rows if row.messages != 0]

    def _web_projects(self):
        state = self._web_state_dir()
        if state is None:
            return []
        from .folders import listing
        rows = []
        current = os.path.realpath(str(self.project))
        for path, who in listing(state, str(self.project)):
            rows.append({'path': str(path), 'name': os.path.basename(str(path).rstrip('/\\')) or str(path), 'who': who,
                         'current': os.path.realpath(path) == current})
        return rows

    def _web_models(self):
        from . import keystore
        from .model_catalog import build_rows, load_cache, load_servers
        key_state = {'nvidia': keystore.has_key(keystore.NVIDIA), 'openai': keystore.has_key(keystore.OPENAI)}
        servers = load_servers()
        for server in servers:
            key_state['custom:' + server.slug] = (keystore.has_key(keystore.slot_for_env(server.key_env))
                                                  if server.key_env else True)
        state = self._web_state_dir()
        profile = getattr(getattr(self.agent, 'provider', None), 'profile', None)
        try:
            host = self._models_host()
        except Exception:  # noqa: BLE001
            host = None
        rows = build_rows(profile, key_state=key_state, cache=load_cache(state) if state else None, servers=servers,
                          host=host)
        rows = [row for row in rows if row.provider != 'nvidia' and 'nvidia.com' not in str(getattr(row, 'base_url', '') or '')
                or row.kind == 'model' and profile is not None and row.text == getattr(profile, 'model', None)
                and row.provider == 'current']
        self._web_rows = rows
        current = getattr(profile, 'model', None) or self.model
        return [{'index': index, 'kind': row.kind, 'provider': row.provider, 'title': row.text,
                 'badges': list(row.badges or ()), 'context': row.context, 'note': row.note, 'action': row.action,
                 'needs_key': bool(row.key_env) and not keystore.has_key(keystore.slot_for_env(row.key_env)),
                 'key_env': row.key_env, 'current': row.kind == 'model' and row.text == current,
                 'removable': self._models_removable(row)}
                for index, row in enumerate(rows)]

    def _web_remove_model(self, index):
        """Delete a model of this computer's Ollama (with its «…ctxNk» twins) from the disk."""
        from .local_models import RUNNERS, base, remove_model, twins_of
        rows = getattr(self, '_web_rows', None) or []
        if not 0 <= index < len(rows) or not self._models_removable(rows[index]):
            raise ValueError('Удалять можно только модели Ollama этого компьютера')
        name = rows[index].text
        profile = getattr(getattr(self.agent, 'provider', None), 'profile', None)
        current = getattr(profile, 'model', None) or self.model or ''
        if current in [name] + twins_of(name, [current]):
            raise ValueError('«%s» сейчас отвечает в этой сессии — сначала выберите другую модель' % current)
        removed, freed, problem = remove_model(base(RUNNERS[0]), name)
        self._web_refresh(rows[index].provider)
        return {'ok': bool(removed) and not problem, 'removed': removed, 'freed': freed, 'problem': problem,
                'rows': self._web_models()}

    def _web_refresh(self, provider_key):
        from . import keystore
        from .model_catalog import CatalogError, fetch_models, providers, save_cache
        provider = next((item for item in providers() if item.key == provider_key), None)
        if provider is None:
            raise ValueError('Неизвестный поставщик')
        slot = keystore.slot_for_env(provider.key_env) if provider.key_env else None
        key = (os.environ.get(provider.key_env, '').strip() or (keystore.stored_key(slot) if slot else '')) if provider.key_env else ''
        try:
            models = fetch_models(provider.base_url, key, chat_only=provider.key == 'openai')
        except CatalogError as exc:
            return {'ok': False, 'error': provider.title + ': список не обновлён — ' + str(exc)}
        state = self._web_state_dir()
        if state is not None:
            save_cache(state, provider.key, provider.base_url, models)
        return {'ok': True, 'count': len(models)}

    def _web_action(self, action):
        ""
        def go():
            try:
                if self.picker is not None:
                    self.close_theme_picker()
                self.open_model_picker()
                index = next((i for i, row in enumerate(self.models_rows) if row.action == action), None)
                if index is None:
                    self.notice('Это действие сейчас недоступно.')
                    return
                self.models_index = index
                self._models_enter()
            except Exception as exc:  # noqa: BLE001
                self.notice('Не открылось: ' + str(exc))
        self._dispatch(go)
        return {'ok': True, 'window': True}

    def _web_exit(self, result):
        self._dispatch(lambda: self.exit_with_draft(result=result))

    def _web_navigate(self, action, ident):
        ""
        from .navigation_ui import _prepare_retrying, navigation_refusal, other_model
        if self.agent is None:
            raise ValueError('Сначала выберите модель (Ctrl+M)')
        reason = self.navigation_blocker(opening=action == 'resume')
        if reason:
            raise ValueError(reason)
        prepare = getattr(self.terminal, 'prepare_navigation', None)
        if not callable(prepare):
            raise ValueError('Этот запуск не переходит между сессиями')
        selection = None
        if action == 'resume':
            if ident and ident == getattr(self, 'session_id', None):
                return {'ok': True, 'same': True}
            if self.office_window():
                self.continue_on_this_model(ident)
                return {'ok': True, 'continued': True}
            selection = self._web_selections.get(ident)
            if selection is None:
                self._web_sessions()
                selection = self._web_selections.get(ident)
            if selection is None:
                row = getattr(self, 'navigation_rows', {}).get(ident)
                if row is not None and getattr(row, 'classification', '') != 'child':
                    self.continue_on_this_model(ident)
                    return {'ok': True, 'continued': True}
                raise ValueError('Сессия недоступна')
        try:
            request = _prepare_retrying(prepare, action, selection, '')
        except Exception as exc:  # noqa: BLE001 - every refusal is said in words
            if action == 'resume' and other_model(exc):
                self.continue_on_this_model(ident)
                return {'ok': True, 'continued': True}
            raise ValueError(navigation_refusal(exc)) from None
        try:
            self._web_exit({'navigation': request})
        except BaseException:
            request.close()
            raise
        return {'ok': True}

    def _web_open_project(self, path):
        if self.state.busy:
            raise ValueError('Дождитесь конца ответа')
        from .connections import validate_project
        target = validate_project(path)
        self._web_exit({'project': target, 'from_project': str(self.project), 'draft': ''})
        return {'ok': True}

    def _web_files(self, text):
        """Project files for «@» in the window's input: git's list (or a bounded walk), best matches first."""
        import subprocess as _subprocess
        root = str(self.project)
        cache = getattr(self, '_web_files_cache', None)
        if cache is None or cache[0] != root or time.time() - cache[1] > 30:
            names = []
            try:
                done = _subprocess.run(['git', '-C', root, 'ls-files', '-co', '--exclude-standard'], capture_output=True,
                                       text=True, timeout=8, stdin=_subprocess.DEVNULL)
                if done.returncode == 0:
                    names = [line for line in done.stdout.splitlines() if line][:50000]
            except (OSError, _subprocess.SubprocessError):
                names = []
            if not names:
                skip = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'dist', 'build', 'target'}
                for folder, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if d not in skip and not d.startswith('.')]
                    here = os.path.relpath(folder, root).replace(os.sep, '/')
                    names += [name if here == '.' else here + '/' + name for name in files]
                    if len(names) > 20000:
                        break
            cache = self._web_files_cache = (root, time.time(), names)
        words = [word for word in str(text or '').lower().split() if word]
        names = cache[2]
        if not words:
            return names[:30]
        hits = [name for name in names if all(word in name.lower() for word in words)]
        hits.sort(key=lambda name: (not name.lower().rsplit('/', 1)[-1].startswith(words[0]), len(name)))
        return hits[:30]

    def _web_settings(self):
        """The knobs of [unicore] for the window's own settings: the same values /settings shows in the terminal."""
        from . import runtime_settings as rs
        from .tone import describe as tone_describe
        from .temperature import last as temperature_last
        values = rs.values()
        profile = getattr(getattr(self.agent, 'provider', None), 'profile', None)
        compactor = getattr(self.agent, 'compaction', None)
        return {'values': values, 'limits': {key: list(pair) for key, pair in rs.LIMITS.items()},
                'choices': {key: list(items) for key, items in rs.CHOICES.items()},
                'profile': {'max_output': getattr(profile, 'max_output', None), 'timeout': getattr(profile, 'timeout', None),
                            'context_window': getattr(profile, 'context_window', None)},
                'autocompact': None if compactor is None else compactor.settings.threshold,
                'keep_turns': None if compactor is None else compactor.settings.keep_turns,
                'tone': tone_describe(), 'memory': bool(getattr(self.terminal, 'memory', None)) if getattr(self, 'terminal', None) else False,
                'review': self._web_review_on(),
                'temperature_now': temperature_last(), 'autotemp': _autotemp_saved()}

    def _web_review_on(self):
        memory = getattr(getattr(self, 'terminal', None), 'memory', None)
        try:
            return bool(memory.review_enabled()) if memory is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _web_settings_set(self, data):
        from . import runtime_settings as rs
        key, value = str(data.get('key') or ''), data.get('value')
        if key == 'autocompact':
            compactor = getattr(self.agent, 'compaction', None)
            if compactor is None:
                raise ValueError('Сжатие недоступно без модели')
            compactor.settings.set_threshold('off' if value in (None, 'off', False) else str(value))
        elif key == 'review':
            memory = self._web_memory()
            memory.set_review(bool(value))
        elif key in ('secure', 'extreme', 'rage', 'secure_pro', 'local_power'):
            done = threading.Event()
            box = {}

            def flip():
                try:
                    if key == 'local_power':
                        if value not in ('normal', 'max'):
                            raise ValueError('Мощность: normal или max')
                        from .local_models import set_power
                        set_power(self, value)
                    elif key == 'secure_pro':
                        from .secure_pro import command
                        command(self, 'on' if value else 'off')
                    else:
                        from importlib import import_module
                        import_module('.' + key, __package__).command(self, 'on' if value else 'off')
                except Exception as exc:  # noqa: BLE001
                    box['error'] = str(exc)
                done.set()
            self._dispatch(flip)
            done.wait(10)
            if 'error' in box:
                raise ValueError(box['error'])
        else:
            if key not in rs.DEFAULTS:
                raise ValueError('Неизвестная настройка')
            rs.set_value(key, value)
        self._web_push_state()
        return {'ok': True, 'settings': self._web_settings()}

    def _web_memory(self):
        memory = getattr(self.terminal, 'memory', None) if getattr(self, 'terminal', None) is not None else None
        if memory is None:
            raise ValueError('Память выключена в этом запуске (--no-memory, Office или окно модели меньше 32k).')
        return memory

    def _web_learning(self):
        """Журнал самообучения: what [unicore] saved, changed, archived or dropped about the person and the project."""
        from . import learning_log
        from .self_review import review_status
        memory = self._web_memory()
        now = [{'target': target, 'text': new, 'old': old} for target, new, old in getattr(memory, 'session_learned', [])]
        try:
            review = review_status(self.terminal).strip()
        except Exception:  # noqa: BLE001
            review = ''
        return {'entries': learning_log.read(memory.base, 300), 'session': now, 'review': review,
                'review_on': bool(memory.review_enabled()), 'project': os.path.basename(str(self.project))}

    def _web_portrait(self):
        """Портрет: what the agent understood about the person — measured style, inferred observations with their
        quotes, and the explicit «запомни» entries; plus this project's memory."""
        from . import style
        from .memory_usage import usefulness
        memory = self._web_memory()
        model = getattr(memory, 'user_model', None)
        state = memory.state
        try:
            data = style.load(state)
            traits = [label for label, _ in style.traits(data)]
            measured = int(data.get('count') or 0)
        except Exception:  # noqa: BLE001
            traits, measured = [], 0
        observations, summary, enabled = [], '', False
        if model is not None:
            from .user_model import FACETS, UserModel, _score
            raw = sorted(model.observations(), key=_score, reverse=True)
            observations = [dict(UserModel.public(item), facet_title=FACETS.get(item.get('facet'), item.get('facet')),
                                 projects=item.get('projects', []), explicit=bool(item.get('explicit')))
                            for item in raw]
            summary, enabled = model.summary(), model.enabled()

        def entries(target):
            try:
                records = memory.usage_logs[target].load()
                from .memory_usage import key as usage_key
                now = time.time()
                return [{'text': entry, 'used': round(usefulness(records.get(usage_key(entry), {}), now), 2)}
                        for entry in memory.entries(target)]
            except Exception:  # noqa: BLE001
                return [{'text': entry, 'used': None} for entry in memory.entries(target)]
        return {'style': traits, 'style_messages': measured, 'style_needs': style.MIN_MESSAGES,
                'observations': observations, 'summary': summary, 'model_on': enabled,
                'user': entries('user'), 'project_memory': entries('project'),
                'archived': {'user': len(memory.archived('user')), 'project': len(memory.archived('project'))},
                'project': os.path.basename(str(self.project))}

    def _web_portrait_change(self, data):
        """The person corrects the portrait: «это не про меня» for an observation, or drops a memory entry."""
        from . import learning_log
        memory = self._web_memory()
        op = str(data.get('op') or '')
        with learning_log.source('person'):
            if op == 'forget':
                model = getattr(memory, 'user_model', None)
                if model is None:
                    raise ValueError('Модель «о вас» выключена')
                found = model.forget(str(data.get('id') or ''))
                if len(found) != 1:
                    raise ValueError('Не нашёл это наблюдение — обновите окно')
                return {'ok': True}
            if op == 'remove':
                target = str(data.get('target') or '')
                text = str(data.get('text') or '')
                if target not in ('user', 'project') or not text:
                    raise ValueError('Что удалить?')
                memory.change({'target': target, 'action': 'remove', 'old_text': text})
                return {'ok': True}
        raise ValueError('Неизвестное действие')

    def _web_host(self):
        ""
        try:
            from host import webmenu
        except ImportError as exc:
            raise ValueError('HOST не установлен рядом с [unicore]: ' + str(exc)) from None

        def use_model(base_url, model, context, slots=1):
            from .config import ModelProfile
            if self.state.busy:
                raise RuntimeError('[unicore] ещё отвечает: модель переключится, когда он закончит — '
                                   'или остановите ответ и подключите снова')
            window = max(4096, int(context or 32768))
            profile = ModelProfile(model=model, base_url=base_url.rstrip('/'), api_key_env='', context_window=window,
                                   max_output=min(8192, max(1024, window // 4)), slots=max(1, int(slots or 1)),
                                   timeout=300.0)
            done, box = threading.Event(), {}

            def switch():
                try:
                    box['result'] = self._web_switch(profile)
                except Exception as exc:  # noqa: BLE001
                    box['error'] = str(exc)
                done.set()
            self._dispatch(switch)
            done.wait(30)
            if 'error' in box:
                raise RuntimeError(box['error'])

        # one menu for the whole app: a session that changes (a model switch opens a new one) takes it over
        return webmenu.shared().bind(lambda event: self.web.broadcast(dict(event, type='host')), use_model)

    def _web_use_model(self, index):
        if self.state.busy:
            raise ValueError('Дождитесь конца ответа')
        if not self._web_rows:
            self._web_models()
        if not 0 <= index < len(self._web_rows):
            raise ValueError('Нет такой строки')
        row = self._web_rows[index]
        if row.kind == 'action':
            return self._web_action(row.action)
        if row.kind != 'model':
            raise ValueError('Это не модель')
        from . import keystore
        if row.key_env and not keystore.load_into_env(row.key_env):
            return {'ok': False, 'need_key': row.key_env, 'provider': row.provider}
        from .model_catalog import profile_for
        return self._web_switch(profile_for(row, getattr(getattr(self.agent, 'provider', None), 'profile', None)))

    def _web_switch(self, profile):
        """Work on `profile` from now on: a new session on it, the conversation carried over as in /model."""
        from .model_catalog import write_profile
        from .model_switch import ModelSwitch, carry_preview
        from .web_shell import remember_profile
        path = write_profile(profile)
        remember_profile(path)
        if self.agent is None:
            self._web_exit({'profile': path, 'selected_profile': profile, 'model_source': None, 'project': str(self.project)})
            return {'ok': True}
        try:
            messages = self.agent.store.load(self.session_id)['messages']
        except Exception:  # noqa: BLE001
            messages = []
        preview, count = carry_preview(messages, origin_session=self.session_id, previous_model=self.model,
                                       window=profile.context_window)
        switch = ModelSwitch(path, profile, self.model, self.session_id, preview, '', count)
        self._web_exit({'model_switch': switch, 'project': str(self.project), 'draft': ''})
        return {'ok': True}


# ------------------------------------------------------------------ helpers

def file_diff(project, name, arguments):
    """A unified diff of an edit against the file as it is now: {path, text, added, removed}; None otherwise."""
    if not isinstance(arguments, dict) or name not in ('edit_file', 'multi_edit', 'write_file'):
        return None
    import difflib
    path = str(arguments.get('path') or '')
    try:
        target = (Path(str(project)) / path).resolve()
        current = target.read_text(encoding='utf-8') if target.is_file() and target.stat().st_size < 4_000_000 else None
    except (OSError, ValueError):
        current = None
    if name == 'write_file':
        before, after = current or '', arguments.get('content') if isinstance(arguments.get('content'), str) else ''
    else:
        edits = ([arguments] if name == 'edit_file' else
                 [e for e in arguments.get('edits') or [] if isinstance(e, dict)] if isinstance(arguments.get('edits'), list) else [])
        if current is not None:
            before = after = current
            from .edit_match import replace as tolerant_replace
            for edit in edits:
                old, new = edit.get('old_text'), edit.get('new_text')
                if not isinstance(old, str) or not isinstance(new, str) or not old:
                    continue
                if edit.get('replace_all') is True:
                    after = after.replace(old, new)
                else:
                    changed, _ = tolerant_replace(after, old, new)      # the same place the tool will use
                    after = changed if changed is not None else after
        else:
            before = '\n'.join(str(e.get('old_text') or '') for e in edits)
            after = '\n'.join(str(e.get('new_text') or '') for e in edits)
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), 'a/' + path, 'b/' + path, lineterm='', n=3))
    added = sum(1 for line in lines[2:] if line.startswith('+'))
    removed = sum(1 for line in lines[2:] if line.startswith('-'))
    return {'path': path, 'text': '\n'.join(lines[2:1500]), 'added': added, 'removed': removed,
            'new_file': current is None and name == 'write_file', 'truncated': len(lines) > 1500}


def history(agent, session_id):
    try:
        messages = agent.store.load(session_id)['messages']
    except Exception:  # noqa: BLE001
        return []
    out = []
    from .tool_labels import intent_line, result_mark
    for message in messages:
        role = message.get('role')
        if role == 'system':
            continue
        content = message.get('content')
        if isinstance(content, list):
            content = '\n'.join(part.get('text', '') for part in content if isinstance(part, dict))
        item = {'role': role, 'content': content if isinstance(content, str) else ''}
        if message.get('tool_calls'):
            item['tools'] = []
            for call in message['tool_calls']:
                if not isinstance(call, dict):
                    continue
                function = call.get('function') or {}
                try:
                    arguments = json.loads(function.get('arguments') or '{}')
                except (TypeError, ValueError):
                    arguments = {}
                try:
                    line = intent_line(function.get('name'), arguments)
                    label = line[0] if isinstance(line, tuple) else str(line)
                except Exception:  # noqa: BLE001
                    label = function.get('name')
                item['tools'].append({'id': call.get('id'), 'name': function.get('name'), 'label': label,
                                      'arguments': arguments if isinstance(arguments, dict) else {}})
        if role == 'tool':
            item['name'] = message.get('name')
            item['tool_call_id'] = message.get('tool_call_id')
            item['mark'] = result_mark(item['content']).strip()
            item['content'] = item['content'][:20000]
        out.append(item)
    return out[-1500:]


def _autotemp_saved():
    try:
        from .autotemp import saved
        return saved()
    except Exception:  # noqa: BLE001
        return None


def commands_list(tui):
    """Every command of the terminal, with whether it can run now (the same rules as its command menu)."""
    from .commands import COMMANDS
    try:
        context = tui.command_context()
    except Exception:  # noqa: BLE001
        context = None
    out = []
    for spec in COMMANDS:
        reason = ''
        if context is not None:
            try:
                reason = spec.unavailable(context, '')
            except Exception:  # noqa: BLE001
                reason = ''
        reason = reason or WINDOW_ONLY.get(spec.name, '')
        out.append({'name': spec.name, 'aliases': list(spec.aliases), 'help': spec.description,
                    'arguments': bool(spec.arguments), 'suggestions': list(spec.suggestions or ()), 'unavailable': reason})
    try:
        for name, description in (tui._custom_menu() or []):
            out.append({'name': name, 'aliases': [], 'help': description, 'arguments': True, 'suggestions': [], 'unavailable': ''})
    except Exception:  # noqa: BLE001
        pass
    return out


def _version():
    try:
        from . import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return ''


def _workflow_head(tui):
    """«◆ Workflow · 1 из 3 готово · 0:42» while the office works in this turn (the window's Workflow button)."""
    try:
        from .background_ui import _workflow
        flow = _workflow(tui)
        return flow[0] if flow else ''
    except Exception:  # noqa: BLE001 - the state never fails for this
        return ''
