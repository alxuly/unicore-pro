"""WSL: the model server runs on Windows, and its address as seen from Linux is not stable.

In NAT mode Windows is the default gateway (172.x.x.1, a new address after a restart); in mirrored mode it is
127.0.0.1 and the old gateway address answers nothing at all. A server saved under yesterday's address then hangs
every request until its timeout («думает» forever, «сервер не ответил за 10 с»). Here a connection to a private
IPv4 address that does not answer within a second is sent to the address where the same port does answer:
127.0.0.1 first, then the NAT gateway. Only inside WSL, only for private/loopback IPv4, only to this machine's own
Windows side; public hosts are never touched. UNICORE_WSL_NET=0 switches it off.
"""
import ipaddress
import os
import socket
import struct
import subprocess
import time

_real = socket.create_connection
_cache = {}          # (host, port) -> (valid until, host to use)
_mode = []           # the networking mode, asked once
moved = {}           # 'host:port' -> the address used instead, for /doctor and the model menu
PROBE = 1.0
KEEP = 30.0


def is_wsl():
    if os.environ.get('UNICORE_WSL_NET') == '0' or os.name != 'posix':
        return False
    try:
        with open('/proc/version', encoding='utf-8', errors='replace') as stream:
            return 'microsoft' in stream.read().lower()
    except OSError:
        return False


def private(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == 'localhost'
    return address.version == 4 and (address.is_private or address.is_loopback)


def networking_mode():
    """'mirrored', 'nat' or '' (unknown: wslinfo is missing on old WSL)."""
    if not _mode:
        mode = ''
        try:
            done = subprocess.run(['wslinfo', '--networking-mode'], capture_output=True, text=True, timeout=3)
            mode = done.stdout.strip().lower() if done.returncode == 0 else ''
        except (OSError, subprocess.SubprocessError):
            pass
        _mode.append(mode)
    return _mode[0]


def gateway(route='/proc/net/route'):
    """The default gateway: in NAT mode this is the Windows host."""
    try:
        with open(route, encoding='ascii', errors='replace') as stream:
            for line in stream.readlines()[1:]:
                fields = line.split()
                if len(fields) > 3 and fields[1] == '00000000' and int(fields[3], 16) & 2:
                    return socket.inet_ntoa(struct.pack('<L', int(fields[2], 16)))
    except (OSError, ValueError, struct.error):
        pass
    return None


def candidates(host, *, mode=None, via=None):
    """Other addresses of this machine's Windows side, most likely first. The gateway counts only where it is
    Windows itself: NAT mode, or (mode unknown) an address from WSL's own 172.16/12 range — in mirrored mode the
    gateway is the home router, and a prompt must never go there."""
    mode = networking_mode() if mode is None else mode
    via = gateway() if via is None else via
    result = ['127.0.0.1']
    if via and mode != 'mirrored':
        try:
            inside = ipaddress.ip_address(via) in ipaddress.ip_network('172.16.0.0/12')
        except ValueError:
            inside = False
        if mode == 'nat' or inside:
            result.append(via)
    same = {host, '127.0.0.1'} if host == 'localhost' else {host}
    return [item for item in result if item not in same]


def _answers(host, port, timeout):
    try:
        _real((host, port), timeout).close()
        return True
    except OSError:
        return False


def resolve(host, port, *, probe=_answers, others=candidates, now=time.monotonic):
    """The host to connect to instead of `host` (usually `host` itself)."""
    if not private(host):
        return host
    key = (host, port)
    hit = _cache.get(key)
    if hit is not None and hit[0] > now():
        return hit[1]
    chosen = host
    if not probe(host, port, PROBE):
        for other in others(host):
            if probe(other, port, PROBE):
                chosen = other
                break
    _cache[key] = (now() + KEEP, chosen)
    label = '%s:%s' % (host, port)
    if chosen != host:
        moved[label] = '%s:%s' % (chosen, port)
    else:
        moved.pop(label, None)
    return chosen


def install():
    """Route this process's connections through resolve(). Once; a no-op outside WSL."""
    if not is_wsl() or getattr(socket.create_connection, '_unicore_wsl', False):
        return False

    def create_connection(address, *args, **kwargs):
        try:
            other = resolve(address[0], address[1])
            if other != address[0]:
                address = (other,) + tuple(address[1:])
        except Exception:     # noqa: BLE001 - a helper never breaks a connection that would have worked
            pass
        return _real(address, *args, **kwargs)

    create_connection._unicore_wsl = True
    socket.create_connection = create_connection
    return True
