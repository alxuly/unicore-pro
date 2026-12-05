"""/editor on Windows: the current input in Notepad, back into the input field. Never submitted automatically.

The POSIX /editor (external_editor.py) holds directory descriptors and a private draft store, which Windows does
not have. Here: one consent, the text goes to a temporary file in the user's own %TEMP% (plain text, deleted
afterwards), Notepad opens it without waiting (Windows 11's Notepad may return before its window closes), and
«Готово» reads the saved file back into the input. Sending it is a separate Enter, as everywhere.
"""
import os
import shutil
import subprocess
import tempfile

LIMIT = 262144
CONSENT = ('Текущий ввод откроется в Блокноте. Текст на время правки лежит во временном файле в вашей папке '
           'TEMP открытым текстом и удаляется после «Готово» или «Отмена». Сохраните файл в Блокноте (Ctrl+S), '
           'закройте его и нажмите «Готово»: текст вернётся в поле ввода. Модели ничего не отправляется — '
           'отправка только отдельным Enter.')
WAITING = 'Блокнот открыт: {path}\nСохраните файл (Ctrl+S), закройте Блокнот и нажмите «Готово». «Отмена» оставит прежний ввод.'


def notepad():
    root = os.environ.get('SYSTEMROOT') or os.environ.get('WINDIR') or r'C:\Windows'
    for candidate in (os.path.join(root, 'System32', 'notepad.exe'), os.path.join(root, 'notepad.exe')):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which('notepad')


def read_back(path):
    with open(path, 'rb') as stream:
        raw = stream.read(LIMIT * 4 + 1)
    if raw.startswith(b'\xef\xbb\xbf'):
        raw = raw[3:]
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16')
    else:
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            text = raw.decode('mbcs' if os.name == 'nt' else 'cp1251', errors='replace')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if len(text) > LIMIT:
        raise ValueError('too long')
    return text


class Session:
    def __init__(self, original):
        self.directory = tempfile.mkdtemp(prefix='unicore-editor-')
        self.path = os.path.join(self.directory, 'ввод.txt')
        with open(self.path, 'w', encoding='utf-8', newline='\r\n') as stream:
            stream.write(original)
        self.process = None

    def launch(self, program):
        self.process = subprocess.Popen([program, self.path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)

    def close(self):
        shutil.rmtree(self.directory, ignore_errors=True)


def open_editor(ui):
    from prompt_toolkit.widgets import TextArea
    from .tui import button, dialog
    if ui.picker is not None or ui.state.busy or ui.state.closing or ui.pending is not None:
        ui.notice('Внешний редактор недоступен сейчас: дождитесь конца задачи и закройте открытые окна.')
        return False
    program = notepad()
    if not program:
        ui.notice('Блокнот (notepad.exe) не найден; внешний редактор недоступен.')
        return False
    original = ui.editor.text
    state = {}

    def finish(apply):
        session = state.pop('session', None)
        if session is None:
            return
        try:
            if apply:
                text = read_back(session.path)
                if ui.editor.text == original:
                    ui.editor.text = text
                    ui.notice('Текст из Блокнота в поле ввода. Отправка — отдельным Enter.')
                else:
                    ui.notice('Поле ввода изменилось, пока был открыт Блокнот; текст не заменён.')
        except (OSError, ValueError, UnicodeError):
            ui.notice('Не удалось прочитать файл из Блокнота; прежний ввод сохранён.')
        finally:
            session.close()
            ui.picker = None
            ui.app.layout.focus(ui.editor)
            ui.app.invalidate()

    def start():
        try:
            session = Session(original)
        except OSError:
            ui.notice('Не удалось создать временный файл для Блокнота.')
            ui.close_theme_picker()
            return
        try:
            session.launch(program)
        except OSError:
            session.close()
            ui.notice('Блокнот не запустился.')
            ui.close_theme_picker()
            return
        state['session'] = session
        info = TextArea(text=WAITING.format(path=session.path), read_only=True, wrap_lines=True, height=4)
        done = button('Готово', handler=lambda: finish(True))
        cancel_wait = button('Отмена', handler=lambda: finish(False))
        ui.picker = dialog(title='Внешний редактор: Блокнот', body=info, buttons=[cancel_wait, done],
                           with_background=True)
        ui.windows_editor_done = lambda: finish(True)
        ui.app.layout.focus(done)
        ui.app.invalidate()

    consent = TextArea(text=CONSENT, read_only=True, wrap_lines=True, scrollbar=True)
    cancel = button('Отмена', handler=ui.close_theme_picker)
    ui.picker = dialog(title='Открыть ввод в Блокноте?', body=consent, buttons=[cancel, button('Открыть', handler=start)],
                       with_background=True)
    ui.windows_editor_start = start
    ui.app.layout.focus(cancel)
    ui.app.invalidate()
    return False
