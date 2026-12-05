"""«!команда» in the input (as in OpenCode): your own shell command, run here and now in the project folder.

It is the person's command, typed by them, so it runs like in their terminal: their environment, their shell
(cmd.exe on Windows, /bin/sh elsewhere), no approval card. The output is shown at once and, shortened, goes to the
model with the next message, so it can use it. Never run for the model: only from what the person typed.
"""
import os
import subprocess
import sys
import threading
import time

TIMEOUT = 300            # seconds; then the command is stopped
SHOWN = 6000             # characters of output on the screen
TO_MODEL = 4000          # characters of output for the model


def argv(text):
    if sys.platform == 'win32':
        return windows_command(text)
    return ['/bin/sh', '-c', text]


def windows_command(text):
    """cmd.exe in UTF-8 for the person's own command line, exactly as typed.

    cmd converts its own output (echo, dir, set) with the code page it STARTED with: «chcp 65001 & echo привет» in one
    cmd still printed «??????» through a pipe (CI probe, 3.12). So chcp runs in an outer cmd and the command in an inner
    one started after it. The outer cmd must pass the command through untouched: every & | < > ^ ( ) it would read
    as its own (outside quotes as IT counts them) gets a caret, which it removes again on the way in. One string, not
    a list: a list would escape inner quotes as \" which cmd.exe does not understand (!git commit -m "текст")."""
    inner = '"' + text + '"'
    out, quoted = [], False
    for char in inner:
        if char == '"':
            quoted = not quoted
        elif not quoted and char in '&|<>^()':
            out.append('^')
        out.append(char)
    return 'cmd /d /c chcp 65001 >nul & cmd /d /s /c ' + ''.join(out)


def hidden_console():
    """Windows: a console of its own, never shown. Without any console (CREATE_NO_WINDOW, the app) «chcp 65001» has
    nothing to switch; with a hidden one it switches as in a terminal and the inner cmd starts in UTF-8."""
    if sys.platform != 'win32':
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0                                              # SW_HIDE
    return {'creationflags': subprocess.CREATE_NEW_CONSOLE, 'startupinfo': info}


def run_now(text, cwd, timeout=TIMEOUT):
    """(exit code or None on timeout, output) for one command; output is stdout and stderr together."""
    started = time.monotonic()
    try:
        environment = dict(os.environ)
        if sys.platform == 'win32':
            environment.setdefault('PYTHONIOENCODING', 'utf-8')     # Python scripts print UTF-8 too
        done = subprocess.run(argv(text), cwd=cwd, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout, **hidden_console())
        code, raw = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, raw = None, exc.stdout or b''
    except OSError as exc:
        return 127, str(exc), time.monotonic() - started
    output = raw.decode('utf-8', errors='replace')
    if sys.platform == 'win32' and '�' in output:
        try:
            output = raw.decode('oem')               # cmd.exe built-ins print in the console code page
        except (LookupError, UnicodeDecodeError):
            pass
    return code, output.replace('\r\n', '\n'), time.monotonic() - started


def _tail(text, limit):
    return text if len(text) <= limit else '…\n' + text[-limit:]


def submit(tui, value):
    """True when the input was a «!команда» and was taken here."""
    text = value.strip()
    if not text.startswith('!') or len(text) < 2 or text.startswith('!!'):
        return False
    command = text[1:].strip()
    if not command:
        return False
    if tui.state.busy:
        tui.notice('«!команда» — после завершения текущей задачи (или Ctrl-C).')
        return True
    cwd = str(tui.project)
    tui.notice('$ ' + command + '\n  выполняется в ' + cwd + '…')

    def work():
        code, output, seconds = run_now(command, cwd)
        status = ('остановлена через %d с' % TIMEOUT if code is None else 'код %d' % code) + ' · %.1f с' % seconds
        shown = '$ ' + command + '\n' + (_tail(output.rstrip('\n'), SHOWN) or '(вывода нет)') + '\n' + status

        def show():
            tui.notice(shown)
            note = ('[Note from the interface: the user ran a shell command themselves: `' + command[:500] + '` (' + status
                    + '). Output:\n' + _tail(output, TO_MODEL) + '\n]')
            previous = getattr(tui, '_bang_note', '')
            tui._bang_note = (previous + '\n\n' + note) if previous else note
        loop = getattr(tui, 'loop', None)
        if loop is not None:
            loop.call_soon_threadsafe(show)
        else:
            show()
    threading.Thread(target=work, name='bang', daemon=True).start()
    return True
