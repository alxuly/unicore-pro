"""Copy text to the clipboard — of the device the person is looking at.

Locally: macOS /usr/bin/pbcopy; Windows clip.exe (UTF-16 with a BOM, so Cyrillic survives); WSL — the Windows
clip.exe; Linux wl-copy, xclip or xsel when a display is present.
Over SSH (1.12 «копирование текста не работает»: from Termius on a phone pbcopy/clip.exe filled the clipboard of the
far machine and still said «Скопировано») the terminal itself is asked first — OSC 52, which reaches the phone or
laptop the person types on if that terminal allows it — and inside tmux through tmux (load-buffer -w). OSC 52 gives
no answer, so «terminal» means «sent», not «done»; the interface says so and points to /settings → «Мышь»: with the
mouse given back to the terminal, its own selection and copy work everywhere.
"""
import base64
import os
import shutil
import subprocess
import sys

from . import platform_compat

LIMIT = 1 << 20          # one copy never exceeds 1 MiB
OSC52_LIMIT = 74994      # larger payloads are dropped by most terminals


def remote(env=None) -> bool:
    """Is the person on another device (SSH; UNICORE_REMOTE=1 when a launcher knows better, e.g. SSH into WSL)?"""
    env = os.environ if env is None else env
    if _remote_env(env):
        return True
    if env is os.environ and env.get('TMUX'):
        # Inside tmux the program may have been started from another connection than the one looking now:
        # ask about the attached client (WSL.cmd over SSH passes UNICORE_REMOTE to it).
        client = _tmux_client_env()
        if client is not None:
            return _remote_env(client)
    return False


def _remote_env(env) -> bool:
    told = env.get('UNICORE_REMOTE', '')
    if told in ('0', '1'):
        return told == '1'
    return bool(env.get('SSH_CONNECTION') or env.get('SSH_CLIENT') or env.get('SSH_TTY'))


def _tmux_client_env():
    try:
        pid = subprocess.run(['tmux', 'display-message', '-p', '#{client_pid}'], capture_output=True, text=True,
                             timeout=2, check=False).stdout.strip()
        raw = open('/proc/' + str(int(pid)) + '/environ', 'rb').read()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    pairs = (item.split(b'=', 1) for item in raw.split(b'\0') if b'=' in item)
    return {key.decode('utf-8', 'replace'): value.decode('utf-8', 'replace') for key, value in pairs}


def _windows_clip():
    root = os.environ.get('SYSTEMROOT') or os.environ.get('WINDIR') or r'C:\Windows'
    path = os.path.join(root, 'System32', 'clip.exe')
    return path if os.path.isfile(path) else shutil.which('clip')


def _wsl():
    try:
        return 'microsoft' in open('/proc/sys/kernel/osrelease', encoding='ascii', errors='ignore').read().lower()
    except OSError:
        return False


def _tool():
    if platform_compat.IS_WINDOWS:
        path = _windows_clip()
        return [path] if path else None
    if sys.platform == 'darwin':
        return ['/usr/bin/pbcopy'] if os.access('/usr/bin/pbcopy', os.X_OK) else None
    if os.environ.get('WAYLAND_DISPLAY'):
        path = shutil.which('wl-copy')
        if path:
            return [path]
    if os.environ.get('DISPLAY'):
        path = shutil.which('xclip')
        if path:
            return [path, '-selection', 'clipboard']
        path = shutil.which('xsel')
        if path:
            return [path, '--clipboard', '--input']
    if _wsl():
        path = '/mnt/c/Windows/System32/clip.exe'
        if os.path.isfile(path) or shutil.which('clip.exe'):
            return [path if os.path.isfile(path) else shutil.which('clip.exe')]
    return None


def _system(data):
    tool = _tool()
    if tool is None:
        return False
    env = {key: value for key, value in os.environ.items() if key != 'LC_ALL'}
    env['LC_CTYPE'] = env['LANG'] = 'en_US.UTF-8'      # pbcopy reads bytes in the locale's encoding
    payload = data
    if platform_compat.IS_WINDOWS or tool[0].lower().endswith('clip.exe'):
        # clip.exe reads the console code page unless the text starts with a UTF-16 LE byte order mark.
        payload = b'\xff\xfe' + data.decode('utf-8', 'replace').encode('utf-16-le')
    try:
        done = subprocess.run(tool, input=payload, env=env, timeout=3, check=False,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _terminal(data, output):
    """OSC 52 to the terminal (inside tmux: tmux passes it on with load-buffer -w). True when sent."""
    sent = False
    if os.environ.get('TMUX') and shutil.which('tmux'):
        try:
            sent = subprocess.run(['tmux', 'load-buffer', '-w', '-'], input=data, timeout=3, check=False,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        except (OSError, subprocess.SubprocessError):
            sent = False
    if output is not None and len(data) <= OSC52_LIMIT:
        try:
            output.write_raw('\x1b]52;c;' + base64.b64encode(data).decode('ascii') + '\x07')
            output.flush()
            sent = True
        except Exception:  # noqa: BLE001 - a terminal that cannot take it is not an error of the session
            pass
    return sent


def copy(text, output=None):
    """Returns 'system' (done), 'terminal' (sent to the person's terminal, unconfirmed) or '' (nothing took it)."""
    data = str(text).encode('utf-8', 'replace')[:LIMIT]
    if not data:
        return ''
    if remote():
        # The person is on another device: their terminal first; the far machine's clipboard is no use to them.
        if _terminal(data, output):
            return 'terminal'
        return 'system' if _system(data) else ''
    if _system(data):
        return 'system'
    return 'terminal' if _terminal(data, output) else ''


HELP = ('Если не вставляется — ваш терминал не принимает копирование от программ (OSC 52). Тогда /settings → «Мышь» → '
        'выкл: выделение и копирование станут обычными, как в терминале (на компьютере — ещё можно выделять с Shift).')
