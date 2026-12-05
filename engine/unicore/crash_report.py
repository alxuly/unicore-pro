"""After a crash: say so at the next start, and /report — every log in one zip, nothing secret in it.

A native crash (Windows 0xC0000005, a segfault) leaves its stacks in <state>/logs/native-crash.log (crash_guard),
an interface crash a crash-*.txt. At the next start the person is told once, in plain words, with the way to send
everything at once: /report writes unicore-report-<time>.zip to the Desktop (or the home folder): the logs, the
version, the system and — on Windows — what windows_health finds. Never keys, the keystore, sessions or memory.
"""
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import threading
import time
import zipfile

SEEN = '.crash-seen'
FATAL = ('Windows fatal exception', 'Fatal Python error', 'Segmentation fault')
LOGS = ('native-crash.log', 'ui-errors.log', 'ui-errors.old.log', 'hooks.log')


def _tail(path, size=262144):
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - size))
            return handle.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def previous_crash(folder):
    """(when, kind) of a crash in the run before this one, or None. Call before this run writes its start line."""
    folder = Path(folder)
    text = _tail(folder / 'native-crash.log')
    marker = text.rfind('--- start ')
    if marker >= 0:
        block = text[marker:]
        if any(word in block for word in FATAL):
            return block[len('--- start '):].split(' pid', 1)[0].strip(), 'native'
    seen = folder / SEEN
    try:
        since = seen.stat().st_mtime
    except OSError:
        since = 0.0
    crashes = sorted(folder.glob('crash-*.txt'), key=lambda item: item.stat().st_mtime)
    if crashes and crashes[-1].stat().st_mtime > since:
        try:
            seen.touch()
        except OSError:
            pass
        if since:      # the first look only remembers; crashes from before this feature are old news
            return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(crashes[-1].stat().st_mtime)), 'interface'
    return None


def notice_text(found):
    when, kind = found
    what = 'аварийно закрылся' if kind == 'native' else 'закрылся из-за ошибки интерфейса'
    return ('Прошлый запуск Unicore ' + what + ' (' + when + '). История сохранена. '
            '/report — собрать отчёт одним файлом (логи, версия, система; без ключей), его и пришлите.')


def _desktop():
    for candidate in (Path.home() / 'Desktop', Path.home() / 'OneDrive' / 'Desktop', Path.home()):
        if candidate.is_dir():
            return candidate
    return Path.home()


def system_text(tui=None):
    from . import __version__
    lines = ['Unicore ' + __version__,
             'Система: ' + platform.platform(),
             'Python: ' + sys.version.split()[0] + ' (' + sys.executable + ')',
             'Терминал: ' + ', '.join('%s=%s' % (name, os.environ[name]) for name in
                                     ('TERM', 'TERM_PROGRAM', 'WT_SESSION', 'COLORTERM', 'SSH_CONNECTION')
                                     if name in os.environ),
             'Git: ' + (shutil.which('git') or 'не найден')]
    profile = getattr(getattr(tui, 'agent', None), 'profile', None) if tui is not None else None
    if profile is not None:
        from urllib.parse import urlparse
        lines.append('Модель: %s · сервер %s' % (getattr(profile, 'model', '?'), urlparse(getattr(profile, 'base_url', '')).netloc))
    if sys.platform == 'win32':
        try:
            from .windows_health import explain, inspect
            lines.append('')
            lines.append(explain(inspect()) or 'Сеть Windows: явных проблем не найдено.')
        except Exception as exc:  # noqa: BLE001
            lines.append('Сеть Windows: проверка не удалась (' + type(exc).__name__ + ')')
    return '\n'.join(lines) + '\n'


def build(state_dir, tui=None, out_dir=None):
    """The report zip; returns its path."""
    logs = Path(state_dir) / 'logs'
    target = Path(out_dir) if out_dir else _desktop()
    path = target / ('unicore-report-' + time.strftime('%Y%m%d-%H%M%S') + '.zip')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('system.txt', system_text(tui))
        for name in LOGS:
            source = logs / name
            if source.is_file():
                archive.writestr(name, _tail(source, 2_000_000))
        crashes = sorted(logs.glob('crash-*.txt'), key=lambda item: item.stat().st_mtime)[-10:] if logs.is_dir() else []
        for source in crashes:
            archive.writestr(source.name, _tail(source, 200_000))
    return path


REPO = 'alxuly/unicore-pro'
SECRET = re.compile(r'(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|'
                    r'AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|'
                    r'(?i:bearer|token|api[_-]?key|password|passwd|secret)\s*[:=]\s*\S{6,})')


def redact(text):
    """Keys, tokens and passwords that slipped into a log, replaced before anything leaves the computer."""
    text = SECRET.sub('[скрыто]', str(text or ''))
    home = str(Path.home())
    return text.replace(home, '~') if len(home) > 3 else text


def issue_text(state_dir, what, tui=None):
    """(title, body) of the complaint: the words, the system, the latest errors — redacted."""
    from . import __version__
    what = ' '.join(str(what or '').split())
    title = (what[:70] + ('…' if len(what) > 70 else '')) if what else 'Отчёт о проблеме'
    title = '[report] ' + title + ' · R' + __version__
    logs = Path(state_dir) / 'logs'
    parts = ['### Что случилось', what or '(без описания)', '', '### Система', '```', system_text(tui).strip(), '```']
    errors = _tail(logs / 'ui-errors.log', 6000).strip()
    if errors:
        parts += ['', '### Последние ошибки интерфейса', '```', errors[-3500:], '```']
    crashes = sorted(logs.glob('crash-*.txt'), key=lambda item: item.stat().st_mtime) if logs.is_dir() else []
    if crashes:
        parts += ['', '### Последний вылет (' + crashes[-1].name + ')', '```', _tail(crashes[-1], 4000).strip()[-3000:], '```']
    native = _tail(logs / 'native-crash.log', 4000)
    if any(word in native for word in FATAL):
        parts += ['', '### Аварийное завершение', '```', native.strip()[-2500:], '```']
    parts += ['', '_Отправлено командой /report. Ключей, сессий и памяти здесь нет._']
    return redact(title), redact('\n'.join(parts))


def send_issue(title, body, repo=None, runner=None):
    """(url, '') when the issue was opened with the GitHub CLI of this computer, else (None, why)."""
    import subprocess
    repo = repo or os.environ.get('UNICORE_REPORT_REPO') or REPO
    gh = shutil.which('gh')
    if not gh:
        return None, 'нет GitHub CLI (gh)'
    run = runner or subprocess.run
    try:
        done = run([gh, 'issue', 'create', '--repo', repo, '--title', title, '--body-file', '-'], input=body,
                   capture_output=True, text=True, timeout=45)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, 'gh не запустился (' + type(exc).__name__ + ')'
    if done.returncode == 0:
        found = re.search(r'https://\S+/issues/\d+', done.stdout or '')
        return (found.group(0) if found else (done.stdout or '').strip()[:200]), ''
    reason = ' '.join((done.stderr or done.stdout or '').split())[:160]
    if 'auth login' in reason or 'not logged' in reason.lower():
        return None, 'gh не вошёл в GitHub (gh auth login)'
    if 'Could not resolve' in reason or 'not found' in reason.lower() or 'HTTP 404' in reason:
        return None, 'нет доступа к репозиторию ' + repo
    return None, reason or 'gh вернул ошибку'


def new_issue_url(title, body, repo=None):
    from urllib.parse import quote
    repo = repo or os.environ.get('UNICORE_REPORT_REPO') or REPO
    return 'https://github.com/%s/issues/new?title=%s&body=%s' % (repo, quote(title), quote(body[:5000]))


def command(tui, argument=''):
    """/report [что случилось] in the full-screen interface: the zip, and the complaint to GitHub when it can go."""
    state = getattr(getattr(getattr(tui, 'terminal', None), 'ui', None), 'state_dir', None)
    if not state:
        tui.notice('Отчёт недоступен: нет папки состояния.')
        return True
    try:
        path = build(state, tui)
    except OSError as exc:
        tui.notice('Отчёт не собран: ' + str(exc)[:160])
        return True
    what = (argument or '').strip()
    title, body = issue_text(state, what, tui)
    try:
        (Path(path).with_suffix('.md')).write_text('# ' + title + '\n\n' + body + '\n', encoding='utf-8')
    except OSError:
        pass
    zip_line = ('Zip: ' + str(path) + ' — логи вылетов и ошибок, версия, система' +
                (' и проверка сети Windows' if sys.platform == 'win32' else '') + '; ключей, сессий и памяти там нет.')
    if not what:
        tui.notice(zip_line + '\nЧтобы жалоба ушла автору на GitHub, напишите, что случилось: /report окно зависает, '
                   'когда модель пишет длинный ответ')
        return True
    tui.notice('Отправляю жалобу на GitHub…\n' + zip_line)

    def work():
        url, why = send_issue(title, body)
        if url:
            tui.notice('Жалоба отправлена: ' + url + '\nZip можно приложить к ней или прислать автору.')
            return
        link = new_issue_url(title, body)
        tui.notice('Жалоба не ушла сама: ' + why + '.\nОткройте ссылку — форма уже заполнена (нужен вход в GitHub с доступом к '
                   'репозиторию):\n' + link[:300] + ('…' if len(link) > 300 else '') +
                   '\nТекст жалобы рядом с zip: ' + str(Path(path).with_suffix('.md')) + ' — его и zip можно просто переслать автору.')
        graphical = sys.platform in ('win32', 'darwin') or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')
        if graphical and not os.environ.get('SSH_CONNECTION'):   # never a text browser inside this terminal
            try:
                import webbrowser
                webbrowser.open(link)
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=work, name='unicore-report', daemon=True).start()
    return True
