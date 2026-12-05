"""How busy the computer is, for «Состояние модели» (2.12): graphics cards, processor, memory.

- NVIDIA cards: `nvidia-smi` — load %, memory used/total, temperature, power (Windows, Linux, and WSL, where it
  sees the Windows card);
- Apple Silicon: the GPU's «Device Utilization %» from `ioreg`, its memory is the shared memory;
- processor and memory: /proc on Linux, `top`/`vm_stat` on a Mac, the Windows API on Windows. In WSL a model
  server that is a Windows program does not show in WSL's own /proc — then the Windows numbers are read through
  powershell.exe (one call, about a second; only while the window is open).

Every reader returns None when it cannot tell; nothing here changes anything.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _run(argv, timeout=6):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return done.stdout if done.returncode == 0 else None


def wsl():
    try:
        with open('/proc/sys/kernel/osrelease', encoding='ascii') as handle:
            return 'microsoft' in handle.read().lower()
    except OSError:
        return False


# ------------------------------------------------------------------ graphics

def _nvidia_smi():
    found = shutil.which('nvidia-smi') or shutil.which('nvidia-smi.exe')
    if found:
        return found
    for place in ('/usr/lib/wsl/lib/nvidia-smi', r'C:\Windows\System32\nvidia-smi.exe'):
        if os.path.isfile(place):
            return place
    return None


def gpus():
    """[{name, load, memory_used, memory_total (MB), temperature, power, power_limit}] or [] — NVIDIA or Apple."""
    tool = _nvidia_smi()
    if tool:
        out = _run([tool, '--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit',
                    '--format=csv,noheader,nounits'])
        cards = []
        for line in (out or '').splitlines():
            parts = [part.strip() for part in line.split(',')]
            if len(parts) < 7:
                continue

            def number(text):
                try:
                    return float(text)
                except ValueError:
                    return None
            cards.append({'name': parts[0], 'load': number(parts[1]), 'memory_used': number(parts[2]),
                          'memory_total': number(parts[3]), 'temperature': number(parts[4]),
                          'power': number(parts[5]), 'power_limit': number(parts[6])})
        if cards:
            return cards
    if sys.platform == 'darwin':
        out = _run(['ioreg', '-r', '-d', '1', '-w', '0', '-c', 'IOAccelerator'])
        match = re.search(r'"Device Utilization %"=(\d+)', out or '')
        if match:
            name = (_run(['sysctl', '-n', 'machdep.cpu.brand_string']) or 'Apple').strip()
            return [{'name': name + ' (общая память)', 'load': float(match.group(1)), 'memory_used': None,
                     'memory_total': None, 'temperature': None, 'power': None, 'power_limit': None}]
    return []


# ------------------------------------------------------------------ processor and memory

_last_ticks = {}


def _proc_cpu():
    try:
        with open('/proc/stat', encoding='ascii') as handle:
            fields = [int(value) for value in handle.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    idle, total = fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)
    before = _last_ticks.get('proc')
    _last_ticks['proc'] = (idle, total)
    if before is None:
        time.sleep(0.25)
        return _proc_cpu()
    busy = (total - before[1]) - (idle - before[0])
    return 100.0 * busy / (total - before[1]) if total > before[1] else None


def _proc_memory():
    values = {}
    try:
        with open('/proc/meminfo', encoding='ascii') as handle:
            for line in handle:
                key, _, rest = line.partition(':')
                values[key] = int(rest.split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    total = values.get('MemTotal')
    free = values.get('MemAvailable', values.get('MemFree'))
    return (total - free, total) if total and free is not None else None


def _windows_api():
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + \
                   [(name, ctypes.c_ulonglong) for name in ('total', 'free', 'page_total', 'page_free',
                                                            'virtual_total', 'virtual_free', 'extended')]
    status = Status()
    status.length = ctypes.sizeof(Status)
    memory = None
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        memory = (status.total - status.free, status.total)
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    cpu = None
    if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        now = (idle.value, kernel.value + user.value)
        before = _last_ticks.get('win')
        _last_ticks['win'] = now
        if before is None:
            time.sleep(0.25)
            return _windows_api()
        total = now[1] - before[1]
        cpu = 100.0 * (total - (now[0] - before[0])) / total if total > 0 else None
    return cpu, memory


def _windows_from_wsl():
    """(cpu %, (used, total)) of Windows itself, read from WSL (one powershell.exe call)."""
    shell = shutil.which('powershell.exe') or '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
    if not os.path.isfile(shell) and not shutil.which('powershell.exe'):
        return None, None
    script = ('$c=(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average;'
              '$o=Get-CimInstance Win32_OperatingSystem;'
              '@{cpu=$c;total=$o.TotalVisibleMemorySize;free=$o.FreePhysicalMemory} | ConvertTo-Json -Compress')
    out = _run([shell, '-NoProfile', '-NonInteractive', '-Command', script], timeout=8)
    try:
        data = json.loads((out or '').strip().splitlines()[-1])
        total, free = int(data['total']) * 1024, int(data['free']) * 1024
        return (float(data['cpu']) if data.get('cpu') is not None else None), (total - free, total)
    except (ValueError, KeyError, IndexError, TypeError):
        return None, None


def _mac():
    out = _run(['top', '-l', '1', '-n', '0', '-s', '0'])
    cpu = None
    match = re.search(r'CPU usage:\s*([\d.]+)% user,\s*([\d.]+)% sys', out or '')
    if match:
        cpu = float(match.group(1)) + float(match.group(2))
    memory = None
    total = _run(['sysctl', '-n', 'hw.memsize'])
    stats = _run(['vm_stat'])
    try:
        size = int(re.search(r'page size of (\d+)', stats).group(1))
        pages = {key.strip(): int(value.strip().rstrip('.')) for key, value in
                 (line.split(':', 1) for line in stats.splitlines()[1:] if ':' in line)}
        used = (pages.get('Pages active', 0) + pages.get('Pages wired down', 0)
                + pages.get('Pages occupied by compressor', 0)) * size
        memory = (used, int(total))
    except (AttributeError, ValueError, TypeError):
        pass
    return cpu, memory


def processor_count():
    return os.cpu_count() or 1


def snapshot(windows_side=False):
    """{'cpu': %, 'memory': (used, total) bytes, 'where': 'Windows'|'WSL'|…, 'gpus': [...], 'cores': n}."""
    where = 'этот компьютер'
    if os.name == 'nt':
        cpu, memory = _windows_api()
        where = 'Windows'
    elif sys.platform == 'darwin':
        cpu, memory = _mac()
        where = 'Mac'
    elif windows_side and wsl():
        cpu, memory = _windows_from_wsl()
        where = 'Windows (сервер — программа Windows)'
        if cpu is None and memory is None:
            cpu, memory = _proc_cpu(), _proc_memory()
            where = 'WSL'
    else:
        cpu, memory = _proc_cpu(), _proc_memory()
        where = 'WSL' if wsl() else 'Linux'
    return {'cpu': cpu, 'memory': memory, 'where': where, 'gpus': gpus(), 'cores': processor_count()}


def bar(percent, width=12):
    """▰▰▰▱▱▱ for a percent; '' when unknown."""
    if percent is None:
        return ''
    filled = max(0, min(width, round(width * percent / 100.0)))
    return '▰' * filled + '▱' * (width - filled)


def gb(value):
    return '%.1f ГБ' % (value / 1024 ** 3) if value is not None else '—'
