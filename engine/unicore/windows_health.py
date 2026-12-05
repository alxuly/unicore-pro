""
import re
import subprocess
import sys

LOOPBACK = ('127.0.0.1', 'localhost', '::1', '0.0.0.0', '*', '::')
HOG = 2000          # connections of one process that are certainly a leak
_ROW = re.compile(r'^\s*(\S+)\s+(\d{1,5})\s+(\S+)\s+(\d{1,5})\s*$')


def _run(argv, timeout=20):
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode('utf-8', errors='replace') if done.returncode == 0 else None


def parse_portproxy(text):
    """[(listen_address, listen_port, connect_address, connect_port)] from `netsh interface portproxy show v4tov4`."""
    rules = []
    for line in (text or '').splitlines():
        match = _ROW.match(line)
        if match:
            rules.append((match.group(1), int(match.group(2)), match.group(3), int(match.group(4))))
    return rules


def loops(rules):
    """Rules that forward a port to itself on this computer: each forwarded connection is accepted again."""
    found = []
    for listen, lport, connect, cport in rules:
        if lport == cport and connect.lower() in LOOPBACK and listen.lower() in LOOPBACK + ('127.0.0.1',):
            found.append((listen, lport, connect, cport))
    return found


def parse_netstat(text):
    """{pid: number of TCP connections} from `netstat -ano -p tcp`."""
    counts = {}
    for line in (text or '').splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].upper() == 'TCP' and parts[-1].isdigit():
            pid = int(parts[-1])
            counts[pid] = counts.get(pid, 0) + 1
    return counts


def parse_tasklist(text):
    names = {}
    for line in (text or '').splitlines():
        cells = [cell.strip('"') for cell in re.findall(r'"[^"]*"', line)]
        if len(cells) >= 2 and cells[1].isdigit():
            names[int(cells[1])] = cells[0]
    return names


def services_of(pid):
    """Service names inside a svchost process (tasklist /svc)."""
    text = _run(['tasklist', '/svc', '/fo', 'csv', '/nh', '/fi', 'PID eq %d' % pid])
    for line in (text or '').splitlines():
        cells = [cell.strip('"') for cell in re.findall(r'"[^"]*"', line)]
        if len(cells) >= 3 and cells[1] == str(pid) and cells[2] not in ('N/A', 'Н/Д'):
            return cells[2]
    return ''


def inspect(run=_run):
    """{'loops': [...], 'hogs': [(count, pid, name, services)], 'total': n} — what is wrong right now (Windows)."""
    result = {'loops': [], 'hogs': [], 'total': 0}
    result['loops'] = loops(parse_portproxy(run(['netsh', 'interface', 'portproxy', 'show', 'v4tov4'])))
    counts = parse_netstat(run(['netstat', '-ano', '-p', 'tcp'], 30))
    result['total'] = sum(counts.values())
    heavy = sorted(((count, pid) for pid, count in counts.items() if count >= HOG), reverse=True)[:3]
    if heavy:
        names = parse_tasklist(run(['tasklist', '/fo', 'csv', '/nh']))
        for count, pid in heavy:
            name = names.get(pid, '?')
            extra = services_of(pid) if name.lower() == 'svchost.exe' and run is _run else ''
            result['hogs'].append((count, pid, name, extra))
    return result


def explain(found):
    """Plain Russian: what is wrong and what to do; '' when nothing is found."""
    lines = []
    for listen, lport, connect, cport in found['loops']:
        lines.append('• Правило перенаправления порта замкнуто само на себя: %s:%d → %s:%d. Каждое соединение '
                     'пересылается обратно в то же правило, и Windows заполняется тысячами соединений.'
                     % (listen, lport, connect, cport))
        lines.append('  Удалить (командная строка от имени администратора), затем перезагрузить компьютер:')
        lines.append('  netsh interface portproxy delete v4tov4 listenport=%d listenaddress=%s' % (lport, listen))
    for count, pid, name, services in found['hogs']:
        lines.append('• %s (PID %d%s) держит %d соединений и не закрывает их.'
                     % (name, pid, (', служба ' + services) if services else '', count))
    if not lines:
        return ''
    head = 'Windows: заняты почти все сетевые соединения (сейчас %d TCP).' % found['total']
    tail = ('После устранения причины перезагрузите компьютер — освободятся уже занятые порты. '
            'Пока причина есть, отказывает всё, что работает с сетью: Unicore, Tailscale, браузеры.')
    return '\n'.join([head] + lines + [tail])


def is_exhaustion(exc):
    return isinstance(exc, OSError) and getattr(exc, 'winerror', None) in (10055, 10048) and sys.platform == 'win32'


def startup_failure_text(exc):
    """For a crash at start: the reason in plain words, with what was found on this computer."""
    text = ('Windows не дала Unicore открыть даже внутреннее соединение (WinError %s): в системе закончились сетевые '
            'порты или буферы. Это не ошибка Unicore — что-то на компьютере занимает соединения.' % exc.winerror)
    try:
        found = explain(inspect())
    except Exception:  # noqa: BLE001 - the diagnosis must never hide the original problem
        found = ''
    return text + ('\n' + found if found else
                   '\nЯвной причины не найдено. Перезагрузите компьютер; если повторится — /doctor покажет, '
                   'какая программа держит больше всего соединений.')


# Programs that load their own code into every process and are known to break Python's memory there. Found 22.11 on
# the office PC: a bare python.exe -c "…" with PYTHONMALLOC=malloc_debug printed OK and died with 0xC0000005 on
# exit; the only foreign module in the process was ESET's ebehmoni.dll (Deep Behavioral Inspection).
INJECTORS = {
    'ebehmoni.dll': ('ESET (углублённая проверка поведения, HIPS)',
                     'ESET → Дополнительные настройки (F5) → Защита → HIPS → «Углублённая проверка поведения» → '
                     'Исключения → Изменить → Добавить: {python}'),
    'rtsshooks64.dll': ('RivaTuner Statistics Server (оверлей MSI Afterburner)',
                        'RivaTuner → Add (+) → {python} → Application detection level: None'),
    'rtsshooks.dll': ('RivaTuner Statistics Server (оверлей MSI Afterburner)',
                      'RivaTuner → Add (+) → {python} → Application detection level: None'),
}


def injected():
    """[(dll, program, how to exclude)] for the known injectors loaded in this process. One GetModuleHandleW per
    name: it only looks the module up, loads nothing, and runs nowhere but Windows."""
    if sys.platform != 'win32':
        return []
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        lookup = kernel32.GetModuleHandleW
        lookup.argtypes = (wintypes.LPCWSTR,)
        lookup.restype = wintypes.HMODULE
    except (OSError, AttributeError):
        return []
    found = []
    for dll, (program, how) in INJECTORS.items():
        try:
            if lookup(dll):
                # the real interpreter, not the venv's launcher: the same file for every Unicore version, so the
                # exclusion is added once
                found.append((dll, program, how.format(python=getattr(sys, '_base_executable', '') or sys.executable)))
        except OSError:
            continue
    return found


def injected_text(found):
    if not found:
        return ''
    seen, lines = set(), []
    for dll, program, how in found:
        if program in seen:
            continue
        seen.add(program)
        lines.append('В Unicore встроена чужая программа: ' + program + ' (' + dll + '). Из-за неё Python на этом '
                     'компьютере падает с 0xC0000005 (-1073741819) — даже без Unicore. Добавьте Python в исключения '
                     '(это решаете вы): ' + how)
    return '\n'.join(lines)
