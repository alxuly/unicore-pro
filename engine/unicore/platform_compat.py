"""The few operating-system differences [unicore] needs, in one place.

Rule: on POSIX every helper returns exactly what the expression it replaced returned (ownership, mode, flags,
process groups, locks), so no security check changes there. On Windows:
  - st_uid is always 0 and st_mode only carries the read-only bit, so ownership and mode checks cannot mean
    anything; privacy rests on the per-user profile location (%LOCALAPPDATA%, which other standard users cannot
    open) and on a best-effort `icacls` restriction of the state directory. This is a weaker guarantee than the
    POSIX one (an administrator or a process of the same user can read everything) and is documented as such.
  - there are no directory descriptors and no O_NOFOLLOW: callers use path-based fallbacks and reject symlinks
    and junctions with lstat checks (a race between check and open is possible; POSIX keeps the strict form).
  - a command runs in its own process group and, when the platform allows it, in a Job object that kills the
    whole tree on stop; otherwise `taskkill /T /F` cleans the tree.
Tests force IS_WINDOWS (tests/test_windows_compat.py); always read it as platform_compat.IS_WINDOWS.
"""
import contextlib
import os
import shutil
import stat
import subprocess
import sys
import time

IS_WINDOWS = os.name == 'nt'

O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
O_DIRECTORY = getattr(os, 'O_DIRECTORY', 0)
O_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
O_CLOEXEC = getattr(os, 'O_CLOEXEC', 0)
O_BINARY = getattr(os, 'O_BINARY', 0)      # Windows: without it os.open() descriptors translate newlines

POSIX_ONLY = 'Эта функция работает только на macOS и Linux; на Windows она пока недоступна.'


def ish():
    ""
    if IS_WINDOWS:
        return False
    if os.environ.get('UNICORE_ISH') in ('0', '1'):
        return os.environ['UNICORE_ISH'] == '1'
    try:
        return os.path.isdir('/proc/ish') or 'ish' in os.uname().release.lower()
    except (OSError, AttributeError):
        return False


def windows():
    return bool(IS_WINDOWS)


def getuid():
    """os.getuid() on POSIX; 0 on Windows, where every st_uid is 0 too (no meaningful owner there)."""
    if IS_WINDOWS or not hasattr(os, 'getuid'):
        return 0
    return os.getuid()


def geteuid():
    if IS_WINDOWS or not hasattr(os, 'geteuid'):
        return 0
    return os.geteuid()


def getgid():
    if IS_WINDOWS or not hasattr(os, 'getgid'):
        return 0
    return os.getgid()


def owned_by_me(info):
    """POSIX: info.st_uid == os.getuid(). Windows: True (ownership is not visible through os.stat)."""
    if IS_WINDOWS:
        return True
    return info.st_uid == os.getuid()


def mode_private(info, mask=0o077):
    """POSIX: not (info.st_mode & mask). Windows: True (st_mode has no group/other bits)."""
    if IS_WINDOWS:
        return True
    return not info.st_mode & mask


def mode_is(info, want):
    """POSIX: stat.S_IMODE(info.st_mode) == want. Windows: True."""
    if IS_WINDOWS:
        return True
    return stat.S_IMODE(info.st_mode) == want


def same_place(one, other):
    """True when two paths are the same folder on disk, however they are spelled: «desktop» and «Desktop» on a
    Mac or Windows, a composed and a decomposed «й», /Users and /System/Volumes/Data/Users, a short 8.3 name.
    Comparing the strings calls such a folder «another one» (git prints its own spelling of the path)."""
    try:
        return os.path.samefile(one, other)
    except (OSError, ValueError):
        return False


def has_dir_fd():
    """True where os.open/os.stat accept dir_fd (POSIX). Windows: False, use path-based fallbacks."""
    return not IS_WINDOWS and os.open in os.supports_dir_fd


def is_link_like(path):
    """A symlink, or on Windows also a junction / other reparse point that redirects the path."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if IS_WINDOWS:
        attributes = getattr(info, 'st_file_attributes', 0)
        if attributes & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            return True
    return False


def fchmod(descriptor, mode, path=None):
    """os.fchmod on POSIX; on Windows chmod by path when given (only the read-only bit exists there)."""
    if hasattr(os, 'fchmod') and not IS_WINDOWS:
        os.fchmod(descriptor, mode)
        return
    if path is not None:
        with contextlib.suppress(OSError, NotImplementedError):
            os.chmod(path, mode)


# Locks ----------------------------------------------------------------------------------------------------

def lock(descriptor, *, exclusive=True, blocking=True):
    """fcntl.flock on POSIX (same flags as before). Windows: msvcrt.locking on the first byte.
    Raises BlockingIOError when not blocking and the lock is held elsewhere, as flock does."""
    if not IS_WINDOWS:
        import fcntl
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, flags if blocking else flags | fcntl.LOCK_NB)
        return
    import msvcrt
    while True:
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not blocking:
                raise BlockingIOError(str(exc)) from exc
        time.sleep(0.05)


def unlock(descriptor):
    if not IS_WINDOWS:
        import fcntl
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return
    import msvcrt
    os.lseek(descriptor, 0, os.SEEK_SET)
    with contextlib.suppress(OSError):
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)


# Processes ------------------------------------------------------------------------------------------------

def new_group_kwargs():
    """Popen keywords that put the child in its own process group / session."""
    if not IS_WINDOWS:
        return {'start_new_session': True}
    flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) | getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    return {'creationflags': flags}


def resolve_program(argv, env=None):
    """Windows: CreateProcess finds only .exe files by bare name; resolve `npm` → npm.cmd and the like through
    PATHEXT (shutil.which), never through a shell. POSIX: argv unchanged."""
    if not IS_WINDOWS or not argv:
        return list(argv)
    first = argv[0]
    if os.path.dirname(first):
        return list(argv)
    path = (env or os.environ).get('PATH') if env is not None else None
    found = shutil.which(first, path=path)
    return [found or first, *argv[1:]]


class _Job:
    """A Windows Job object that kills every process in it when terminated or closed (best effort)."""

    def __init__(self):
        self.handle = None
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        except (ImportError, OSError, AttributeError):
            return

        class BASIC(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                        ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                        ('SchedulingClass', wintypes.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ('ReadOperationCount', 'WriteOperationCount',
                        'OtherOperationCount', 'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

        class EXTENDED(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', BASIC), ('IoInfo', IO), ('ProcessMemoryLimit', ctypes.c_size_t),
                        ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t),
                        ('PeakJobMemoryUsed', ctypes.c_size_t)]

        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(handle)
            return
        self.kernel32, self.handle = kernel32, handle

    def assign(self, process):
        if self.handle is None:
            return False
        try:
            return bool(self.kernel32.AssignProcessToJobObject(self.handle, int(process._handle)))
        except (AttributeError, OSError, TypeError, ValueError):
            return False

    def terminate(self):
        if self.handle is None:
            return False
        try:
            done = bool(self.kernel32.TerminateJobObject(self.handle, 1))
        finally:
            self.close()
        return done

    def close(self):
        if self.handle is not None:
            with contextlib.suppress(Exception):
                self.kernel32.CloseHandle(self.handle)
            self.handle = None


def start_group(argv, **kwargs):
    """subprocess.Popen in a new process group; on Windows also in a kill-on-close Job object when possible.
    Returns the Popen object; pass it to stop_group()."""
    kwargs.update(new_group_kwargs())
    if not IS_WINDOWS:
        return subprocess.Popen(argv, **kwargs)
    process = subprocess.Popen(resolve_program(argv, kwargs.get('env')), **kwargs)
    job = _Job()
    process._unicore_job = job if job.assign(process) else None
    if process._unicore_job is None:
        job.close()
    return process


def stop_group_windows(process, timeout=5):
    """Windows: kill the whole tree of a process started by start_group(). Never raises for an exited tree."""
    job = getattr(process, '_unicore_job', None)
    if job is not None and job.terminate():
        process._unicore_job = None
    else:
        try:
            extra = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(process.pid)], capture_output=True,
                           timeout=10, **extra)
        except (OSError, subprocess.SubprocessError):
            pass
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.terminate()   # TerminateProcess on Windows
    process.wait(timeout=timeout)


def decode_output(raw):
    """Command output as text: UTF-8 first; on Windows console tools that print in the OEM code page
    (cp866 for Russian) are decoded with it instead of turning into replacement characters."""
    trimmed = raw
    for _ in range(3):   # a tail may start inside a UTF-8 character
        if trimmed[:1] and 0x80 <= trimmed[0] <= 0xbf:
            trimmed = trimmed[1:]
    try:
        return trimmed.decode('utf-8')
    except UnicodeDecodeError:
        if IS_WINDOWS:
            for codec in ('oem', 'mbcs'):
                try:
                    return raw.decode(codec)
                except (LookupError, UnicodeDecodeError):
                    continue
        return raw.decode('utf-8', errors='replace')


# Environment for child processes --------------------------------------------------------------------------

POSIX_ENV = ('PATH', 'HOME', 'USER', 'LOGNAME', 'TMPDIR', 'TMP', 'TEMP', 'LANG',
             'LC_ALL', 'LC_CTYPE', 'SYSTEMROOT', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT')
# What cmd.exe, Git for Windows, Python and Node need to start; still no keys, tokens or proxy credentials.
WINDOWS_ENV = ('PATH', 'PATHEXT', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP',
               'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'USERNAME', 'USERDOMAIN', 'APPDATA', 'LOCALAPPDATA',
               'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432', 'COMMONPROGRAMFILES',
               'COMMONPROGRAMFILES(X86)', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'OS', 'LANG',
               'PUBLIC', 'ALLUSERSPROFILE', 'DRIVERDATA')


def child_environment(names=None):
    """Allowlisted environment for commands the agent runs (POSIX list unchanged)."""
    if names is None:
        names = WINDOWS_ENV if IS_WINDOWS else POSIX_ENV
    if IS_WINDOWS:
        upper = {key.upper(): value for key, value in os.environ.items()}
        env = {name: upper[name.upper()] for name in names if name.upper() in upper}
        # Python children print in UTF-8 like Unicore reads them: without it «print('вывод')» into a pipe fails with
        # UnicodeEncodeError (cp1252) and the command ends with code 1 (seen on Windows, 25.11). The person's own
        # setting wins.
        env['PYTHONIOENCODING'] = upper.get('PYTHONIOENCODING') or 'utf-8'
        env['PYTHONUTF8'] = upper.get('PYTHONUTF8') or '1'
        return env
    return {name: os.environ[name] for name in names if name in os.environ}


# State location and privacy -------------------------------------------------------------------------------

def restrict_to_user(path):
    """Windows, best effort: remove inherited ACEs and leave full control to the current user only
    (icacls). Returns True when it ran successfully. POSIX: no-op (mode bits do this there)."""
    if not IS_WINDOWS or os.name != 'nt':
        return False
    user = os.environ.get('USERNAME')
    if not user:
        return False
    domain = os.environ.get('USERDOMAIN')
    who = (domain + '\\' + user) if domain else user
    try:
        # the user, SYSTEM and Administrators (SIDs: group names are localized on Russian Windows)
        done = subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', who + ':(OI)(CI)F',
                               '*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F', '/Q'],
                              capture_output=True, timeout=20,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def posix_feature_message(feature):
    return feature + ': работает только на macOS и Linux; на Windows пока недоступно.'


def prefer_ipv4_localhost():
    """Windows: «localhost» resolves to ::1 first, and a refused connect there is not instant as on macOS and
    Linux — Windows retries the SYN and gives up after about two seconds. Ollama, LM Studio and llama-server listen
    on 127.0.0.1 only, so every request to http://localhost:… (the model, /local, the server's health) waited those
    seconds first (4.12). For «localhost» this process now tries 127.0.0.1 first and ::1 after it. Once per process."""
    import socket
    if not IS_WINDOWS or getattr(socket.getaddrinfo, '_unicore_ipv4_first', False):
        return
    real = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        result = real(host, *args, **kwargs)
        name = host.decode('ascii', 'replace') if isinstance(host, bytes) else host
        if isinstance(name, str) and name.lower().rstrip('.') == 'localhost':
            result = sorted(result, key=lambda item: item[0] != socket.AF_INET)      # stable: the rest keep order
        return result

    getaddrinfo._unicore_ipv4_first = True
    socket.getaddrinfo = getaddrinfo


def console_utf8():
    """Windows console: UTF-8 output and input code page, so Russian text and box drawing are not mangled."""
    if not IS_WINDOWS or os.name != 'nt':
        return
    try:
        import ctypes
        kernel32 = ctypes.WinDLL('kernel32')
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
    except (ImportError, OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding='utf-8', errors='replace')


def binary_fmode():
    """Windows: make os.open() descriptors binary by default in this process (the C runtime defaults to text
    mode, which would turn \\n into \\r\\n and stop reading at Ctrl-Z). No-op elsewhere."""
    if not IS_WINDOWS or os.name != 'nt':
        return False
    try:
        import ctypes
        ucrt = ctypes.CDLL('ucrtbase')
        return ucrt._set_fmode(0x8000) == 0
    except (ImportError, OSError, AttributeError):
        return False
