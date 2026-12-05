"""API keys of model providers in the operating system's key store; never in profiles, logs or transcripts.

  macOS   the Keychain through `security` (service "unicore-nvidia", account "nvidia-api" is the one the
          preview launcher already uses, so a key saved by either is seen by both)
  Linux   the desktop keyring through `secret-tool` when a session bus is there, otherwise a file
          ~/.config/unicore/<name>.key with mode 0600 (the launcher's fallback, same file names)
  Windows the Windows Credential Manager (generic credential, target = the service name, e.g.
          "unicore-nvidia"; visible in «Диспетчер учётных данных» → «Учётные данные Windows»), through
          advapi32 CredWriteW/CredReadW/CredDeleteW; if that fails, a file in %LOCALAPPDATA%/Unicore

A profile names only an environment variable (api_key_env). At session start the key for that variable is
loaded from the store into this process's environment, as the launcher does; only the variables listed in
SLOTS or made by `custom_slot` are ever loaded, never arbitrary names.
UNICORE_KEYSTORE=file forces the file store (tests, headless machines).
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from . import platform_compat


@dataclass(frozen=True)
class Slot:
    service: str
    account: str
    env: str
    label: str

    @property
    def file_name(self):
        return self.service[len('unicore-'):] + '.key'


NVIDIA = Slot('unicore-nvidia', 'nvidia-api', 'UNICORE_NVIDIA_KEY', 'NVIDIA API key')
OPENAI = Slot('unicore-openai', 'openai-api', 'UNICORE_OPENAI_KEY', 'OpenAI API key')
SLOTS = {slot.env: slot for slot in (NVIDIA, OPENAI)}
CUSTOM_ENV = re.compile(r'UNICORE_KEY_[A-Z0-9_]{1,40}')


def custom_slot(slug):
    """Key slot of a person's own OpenAI-compatible server; slug: [a-z0-9-]{1,40}."""
    if not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}', slug):
        raise ValueError('Invalid server name')
    return Slot('unicore-custom-' + slug, 'api', 'UNICORE_KEY_' + slug.upper().replace('-', '_'), 'API key ' + slug)


def slot_for_env(name):
    if name in SLOTS:
        return SLOTS[name]
    if isinstance(name, str) and CUSTOM_ENV.fullmatch(name):
        return custom_slot(name[len('UNICORE_KEY_'):].lower().replace('_', '-'))
    return None


def valid_key(key):
    return isinstance(key, str) and 0 < len(key) <= 8192 and all(33 <= ord(c) <= 126 for c in key)


def _run(argv, text=None):
    try:
        return subprocess.run(argv, input=text, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None


def config_dir():
    if platform_compat.IS_WINDOWS:
        return Path(os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')) / 'Unicore'
    return Path(os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')) / 'unicore'


class WindowsCredentials:
    """Generic credentials of the current user in the Windows Credential Manager (ctypes, no dependencies).
    Every method raises OSError when the store cannot be used; callers fall back to the file store."""
    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        try:
            self.advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
        except (AttributeError, OSError) as exc:
            raise OSError('Windows Credential Manager unavailable') from exc
        self.ctypes = ctypes

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [('Flags', wintypes.DWORD), ('Type', wintypes.DWORD), ('TargetName', wintypes.LPWSTR),
                        ('Comment', wintypes.LPWSTR), ('LastWritten', wintypes.FILETIME),
                        ('CredentialBlobSize', wintypes.DWORD), ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)),
                        ('Persist', wintypes.DWORD), ('AttributeCount', wintypes.DWORD),
                        ('Attributes', ctypes.c_void_p), ('TargetAlias', wintypes.LPWSTR),
                        ('UserName', wintypes.LPWSTR)]

        self.CREDENTIAL = CREDENTIAL
        pointer = ctypes.POINTER(CREDENTIAL)
        self.advapi32.CredWriteW.argtypes = (pointer, wintypes.DWORD)
        self.advapi32.CredWriteW.restype = wintypes.BOOL
        self.advapi32.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer))
        self.advapi32.CredReadW.restype = wintypes.BOOL
        self.advapi32.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
        self.advapi32.CredDeleteW.restype = wintypes.BOOL
        self.advapi32.CredFree.argtypes = (ctypes.c_void_p,)
        self.advapi32.CredFree.restype = None

    def read(self, slot):
        ctypes = self.ctypes
        found = ctypes.POINTER(self.CREDENTIAL)()
        if not self.advapi32.CredReadW(slot.service, self.CRED_TYPE_GENERIC, 0, ctypes.byref(found)):
            if ctypes.get_last_error() == self.ERROR_NOT_FOUND:
                return ''
            raise OSError('CredReadW failed')
        try:
            size = found.contents.CredentialBlobSize
            blob = ctypes.string_at(found.contents.CredentialBlob, size) if size else b''
        finally:
            self.advapi32.CredFree(found)
        try:
            return blob.decode('utf-16-le').strip()
        except UnicodeError:
            return ''

    def write(self, slot, key):
        ctypes = self.ctypes
        data = key.encode('utf-16-le')
        buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        credential = self.CREDENTIAL()
        credential.Type = self.CRED_TYPE_GENERIC
        credential.TargetName = slot.service
        credential.Comment = '[unicore] ' + slot.label
        credential.CredentialBlobSize = len(data)
        credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        credential.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = slot.account
        if not self.advapi32.CredWriteW(ctypes.byref(credential), 0):
            raise OSError('CredWriteW failed')

    def delete(self, slot):
        if not self.advapi32.CredDeleteW(slot.service, self.CRED_TYPE_GENERIC, 0):
            if self.ctypes.get_last_error() != self.ERROR_NOT_FOUND:
                raise OSError('CredDeleteW failed')


def _credentials():
    """The Windows store, or None when it cannot be opened (then the file store is used)."""
    try:
        return WindowsCredentials()
    except OSError:
        return None


def backend():
    forced = os.environ.get('UNICORE_KEYSTORE', '').strip().lower()
    if forced == 'file':
        return 'file'
    if platform_compat.IS_WINDOWS:
        return 'wincred'
    if sys.platform == 'darwin' and shutil.which('security'):
        return 'keychain'
    if shutil.which('secret-tool') and os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
        return 'secret-tool'
    return 'file'


def where_text(slot):
    """Where a key of `slot` is kept on this computer, in Russian («в диспетчере учётных данных Windows»).
    One place for every screen: a store missing from a screen's own table once crashed /models on Windows."""
    kind = backend()
    return {'keychain': 'в связке ключей macOS',
            'secret-tool': 'в системном хранилище ключей',
            'wincred': 'в диспетчере учётных данных Windows',
            }.get(kind, 'в файле ' + str(_key_file(slot)) + ' (доступ только у вас)')


def _key_file(slot):
    return config_dir() / slot.file_name


def _read_file(slot):
    try:
        return _key_file(slot).read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        return ''


def stored_key(slot):
    """The saved key or ''. The key stays in memory of this process only."""
    kind = backend()
    if kind == 'keychain':
        out = _run(['security', 'find-generic-password', '-s', slot.service, '-a', slot.account, '-w'])
        key = out.stdout.strip() if out is not None and out.returncode == 0 else ''
        return key if valid_key(key) else ''
    if kind == 'secret-tool':
        out = _run(['secret-tool', 'lookup', 'service', slot.service, 'account', slot.account])
        if out is not None and out.returncode == 0 and valid_key(out.stdout.strip()):
            return out.stdout.strip()
    if kind == 'wincred':
        store = _credentials()
        if store is not None:
            try:
                key = store.read(slot)
            except OSError:
                key = ''
            if valid_key(key):
                return key
    key = _read_file(slot)
    return key if valid_key(key) else ''


def store_key(slot, key):
    """Save `key`; returns where, as a phrase for the person, or '' when it could not be saved."""
    if not valid_key(key):
        return ''
    kind = backend()
    if kind == 'keychain':
        out = _run(['security', 'add-generic-password', '-U', '-s', slot.service, '-a', slot.account,
                    '-l', '[unicore] ' + slot.label, '-w', key])
        if out is not None and out.returncode == 0:
            return 'в связке ключей macOS («' + slot.service + '»)'
    if kind == 'secret-tool':
        out = _run(['secret-tool', 'store', '--label=[unicore] ' + slot.label, 'service', slot.service,
                    'account', slot.account], text=key)
        if out is not None and out.returncode == 0:
            return 'в системном хранилище ключей (secret-tool, «' + slot.service + '»)'
    if kind == 'wincred':
        store = _credentials()
        if store is not None:
            try:
                store.write(slot, key)
                return 'в диспетчере учётных данных Windows («' + slot.service + '»)'
            except OSError:
                pass
    path = _key_file(slot)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name('.' + path.name + '.tmp')
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as out:
            out.write(key + '\n')
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError:
        return ''
    return 'в файле ' + str(path) + ' (доступ только у вас)'


def delete_key(slot):
    """Remove the saved key from the OS store this platform uses and from the file store."""
    kind = backend()
    if kind == 'keychain':
        _run(['security', 'delete-generic-password', '-s', slot.service, '-a', slot.account])
    elif kind == 'secret-tool':
        _run(['secret-tool', 'clear', 'service', slot.service, 'account', slot.account])
    elif kind == 'wincred':
        store = _credentials()
        if store is not None:
            try:
                store.delete(slot)
            except OSError:
                pass
    try:
        _key_file(slot).unlink()
    except OSError:
        pass


def has_key(slot):
    """Set in the environment or saved in the store."""
    return valid_key(os.environ.get(slot.env, '').strip()) or bool(stored_key(slot))


def load_into_env(name):
    """Put the saved key of a known slot into os.environ[name] when it is not there yet. True when present."""
    slot = slot_for_env(name)
    if slot is None:
        return bool(os.environ.get(name or '', '')) if name else False
    if valid_key(os.environ.get(name, '').strip()):
        return True
    key = stored_key(slot)
    if key:
        os.environ[name] = key
        return True
    return False


def remember(slot, key):
    """Store and activate a key in one step: saved to the store, loaded into this process."""
    where = store_key(slot, key)
    os.environ[slot.env] = key
    return where
