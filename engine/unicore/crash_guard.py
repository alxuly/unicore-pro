"""A mistake in one key handler must not close the whole session.

prompt_toolkit lets an exception from a key binding end ``Application.run``: the window closes and the
person loses the screen mid-task. Here a failing handler is written to ``<state>/logs/ui-errors.log``
and reported as a short notice; the session keeps running. Anything that still ends the interface is
written to ``<state>/logs/crash-<time>.txt`` so the cause can be found after the fact.
"""
import os
import time
import traceback
from pathlib import Path

_current = {'tui': None}
_installed = False


def _build_note():
    """Which build and which wcwidth wrote this start line: a crash log alone then says whether the run was
    before or after the wcwidth fix (25.11: a log from R4.0.1–R4.3.3 looked like a fresh crash)."""
    try:
        from . import __version__
        from importlib.metadata import version
        try:
            width = version('wcwidth')
        except Exception:  # noqa: BLE001
            width = '?'
        native = 'C' if os.environ.get('WCWIDTH_PYTHON') != '1' else 'python'
        return ' · unicore ' + __version__ + ' · wcwidth ' + width + ' (' + native + ')'
    except Exception:  # noqa: BLE001 - a note, never a reason not to log
        return ''


def _log_dir(tui):
    state = getattr(getattr(getattr(tui, 'terminal', None), 'ui', None), 'state_dir', None)
    if not state:
        return None
    path = Path(state) / 'logs'
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return None
    return path


def _write(path, text):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as handle:
            handle.write(text)
        return True
    except OSError:
        return False


def record(tui, exc, where):
    """Write the traceback; return the file it went to (or None)."""
    folder = _log_dir(tui)
    if folder is None:
        return None
    text = '--- ' + time.strftime('%Y-%m-%d %H:%M:%S') + ' · ' + where + '\n' + ''.join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)) + '\n'
    path = folder / 'ui-errors.log'
    if path.exists() and path.stat().st_size > 1_000_000:
        try:
            path.replace(folder / 'ui-errors.old.log')
        except OSError:
            pass
    return path if _write(path, text) else None


def record_crash(tui, exc):
    folder = _log_dir(tui)
    if folder is None:
        return None
    path = folder / ('crash-' + time.strftime('%Y%m%d-%H%M%S') + '.txt')
    text = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return path if _write(path, text) else None


_fault = {'file': None}


_SECURITY_VENDORS = (
    # security products that inject a DLL into every process and hook console / network I/O — a frequent cause of
    # native access violations in an unrelated thread. Windows Defender (amsi/mpoav) is left out: it is normal.
    'eset', 'ebeh', 'eamsi', 'nod32', 'epfw', 'edevmon',                 # ESET
    'kaspersky', 'avp', 'klif', 'avast', 'aswhook', 'avg', 'afwhook',    # Kaspersky / Avast / AVG
    'norton', 'symantec', 'mcafee', 'mfe', 'bitdefender', 'bdhook', 'atcuf',
    'sophos', 'hmpalert', 'trend', 'tmmon', 'crowdstrike', 'csagent', 'cylance',
    'sentinel', 'malwarebytes', 'mbae', 'webroot', 'wrusr', 'comodo', 'guard64', 'guard32',
)


def _injected_modules():
    """On Windows: DLLs loaded into THIS process whose name matches a known security vendor. Such a product hooks
    console and network calls in-process, and its hooks are a common cause of the 0xC0000005 crashes above. Returns
    [] off Windows or on any trouble — purely diagnostic."""
    if os.name != 'nt':
        return []
    try:
        import ctypes
        from ctypes import wintypes
        psapi = ctypes.WinDLL('psapi', use_last_error=True)
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        process = kernel32.GetCurrentProcess()
        size = ctypes.sizeof(wintypes.HMODULE) * 2048
        modules = (wintypes.HMODULE * 2048)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModules(process, modules, size, ctypes.byref(needed)):
            return []
        count = min(2048, needed.value // ctypes.sizeof(wintypes.HMODULE))
        buffer = ctypes.create_unicode_buffer(1024)
        hits = []
        for index in range(count):
            if psapi.GetModuleFileNameExW(process, modules[index], buffer, 1024):
                path = buffer.value
                low = path.lower()
                if any(keyword.strip() and keyword in low for keyword in _SECURITY_VENDORS):
                    hits.append(path)
        return sorted(set(hits))
    except Exception:  # noqa: BLE001 - a diagnostic never breaks startup
        return []


def native_log(tui):
    """A crash inside Python itself (Windows 0xC0000005, a segfault) leaves no traceback: faulthandler writes the
    stacks of all threads to <state>/logs/native-crash.log instead. On Windows the start line is followed by any
    injected security-product DLLs, so a crash log alone shows whether an antivirus is hooking the process."""
    import faulthandler
    if _fault['file'] is not None:
        return
    folder = _log_dir(tui)
    if folder is None:
        return
    try:
        handle = open(folder / 'native-crash.log', 'a', encoding='utf-8')
        handle.write('--- start ' + time.strftime('%Y-%m-%d %H:%M:%S') + ' pid ' + str(os.getpid()) + _build_note() + '\n')
        injected = _injected_modules()
        if injected:
            handle.write('    в процесс внедрены модули защиты (возможная причина нативных сбоев): '
                         + '; '.join(injected) + '\n')
        handle.flush()
        faulthandler.enable(file=handle, all_threads=True)
        _fault['file'] = handle
    except (OSError, ValueError, RuntimeError):
        pass


def install(tui):
    """Guard key handlers of this interface (once per process; the newest interface gets the notices)."""
    global _installed
    _current['tui'] = tui
    if _fault['file'] is None:          # before this run's own start line: did the last run crash?
        folder = _log_dir(tui)
        if folder is not None:
            from .crash_report import previous_crash
            try:
                tui._previous_crash = previous_crash(folder)
            except OSError:
                pass
    native_log(tui)
    if _installed:
        return
    from prompt_toolkit.key_binding.key_processor import KeyProcessor
    from prompt_toolkit.renderer import Renderer
    KeyProcessor._call_handler = make_guarded(KeyProcessor._call_handler)
    Renderer.render = make_guarded_render(Renderer.render)
    _installed = True


def make_guarded_render(original):
    """One failed frame is logged and the screen is drawn again from scratch, instead of prompt_toolkit's
    «Unhandled exception in event loop … Press ENTER» over the interface. A frame that keeps failing
    (20 times within a minute) still ends the interface, with the crash log."""
    failures = []

    def guarded(self, app, layout, is_done=False):
        try:
            return original(self, app, layout, is_done)
        except (KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except Exception as exc:     # noqa: BLE001
            current = _current['tui']
            now = time.monotonic()
            failures[:] = [moment for moment in failures if now - moment < 60] + [now]
            if current is None or is_done or len(failures) >= 20:
                raise
            record(current, exc, 'отрисовка экрана')
            try:
                self.reset(leave_alternate_screen=False)      # forget the half-drawn frame: next one is full
                loop = getattr(current, 'loop', None)
                if loop is not None and not loop.is_closed():
                    loop.call_later(0.05, app.invalidate)
            except Exception:     # noqa: BLE001
                pass
            return None
    return guarded


def make_guarded(original):
    def guarded(self, handler, key_sequence):
        try:
            return original(self, handler, key_sequence)
        except (KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except Exception as exc:     # noqa: BLE001 - the point is to keep the session alive
            current = _current['tui']
            if current is None:
                raise
            name = getattr(getattr(handler, 'handler', None), '__name__', '?')
            path = record(current, exc, 'клавиша: ' + name)
            try:
                current.notice('Действие не выполнено из-за внутренней ошибки интерфейса (' + type(exc).__name__
                               + '). Сессия продолжает работу' + ('; подробности: ' + str(path) if path else '') + '.')
                if getattr(current, 'picker', None) is not None and getattr(current, 'pending', None) is None:
                    current.close_theme_picker()
            except Exception:     # noqa: BLE001
                pass
            return None
    return guarded
