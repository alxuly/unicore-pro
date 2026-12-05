"""Explicit DNS/TCP/TLS reachability diagnostic. Never an auth/readiness gate."""
import json
import os
import signal
import subprocess
import sys
import threading
import time

HOSTS = ('api.anthropic.com', 'claude.ai', 'platform.claude.com')
# A fixed stdlib-only child: no HTTP, credentials, proxies, config files or model.
# It validates all answers conservatively, pins one IPv4 address, verifies peer,
# then uses the unchanged system TLS trust store and exact hostname.
CHILD = r'''
import socket,ssl,ipaddress,json,sys
host=sys.argv[1];stage='dns';sock=None;result={'stage':stage,'result':'blocked','error':'unknown'}
try:
 answers=sorted(set(x[4][0] for x in socket.getaddrinfo(host,443,socket.AF_UNSPEC,socket.SOCK_STREAM)))
 stage='address_policy'
 if not 1<=len(answers)<=16:raise ValueError()
 ips=[ipaddress.ip_address(x) for x in answers]
 if any(x.version!=4 or not x.is_global or x.is_reserved or x.is_multicast or x.is_unspecified for x in ips):raise ValueError()
 ip=str(ips[0]);stage='tcp';sock=socket.socket(socket.AF_INET,socket.SOCK_STREAM);sock.settimeout(2);sock.connect((ip,443))
 if sock.getpeername()[:2]!=(ip,443):stage='peer';raise ValueError()
 stage='tls';ctx=ssl.create_default_context();sock=ctx.wrap_socket(sock,server_hostname=host)
 result={'stage':'tls','result':'reachable','error':'none'}
except Exception as error:
 kind=type(error).__name__;allowed={'gaierror','TimeoutError','SSLCertVerificationError','SSLError','ConnectionRefusedError','ConnectionResetError','PermissionError','OSError','ValueError'}
 result={'stage':stage,'result':'blocked','error':kind if kind in allowed else 'unknown'}
finally:
 if sock is not None:
  try:sock.close()
  except Exception:pass
print(json.dumps(result,separators=(',',':')))
'''


def _close_owned(proc):
    clean = True
    try:
        if proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait(timeout=1)
        clean = proc.poll() is not None
    except (OSError, subprocess.SubprocessError):
        clean = False
    try:
        if proc.stdout: proc.stdout.close()
    except (OSError, ValueError):
        clean = False
    return clean


def probe(host, cancel, *, process_factory=subprocess.Popen, clock=time.monotonic):
    if host not in HOSTS:
        raise ValueError('Only fixed official hosts may be diagnosed')
    result = dict(host=host, stage='not_started', result='blocked', error='cancelled' if cancel.is_set() else 'unavailable', cleanup_verified=True)
    if cancel.is_set(): return result
    proc = None
    try:
        proc = process_factory([sys.executable, '-I', '-S', '-B', '-c', CHILD, host],
                               env={'PATH': os.defpath}, cwd='/', stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        deadline = clock() + 7
        while True:
            if cancel.is_set():
                result.update(stage='interrupted', error='cancelled'); break
            if clock() >= deadline:
                result.update(stage='deadline', error='timeout'); break
            try:
                out, _ = proc.communicate(timeout=.1)
            except subprocess.TimeoutExpired:
                continue
            if proc.returncode != 0 or len(out) > 2048:
                result.update(stage='child', error='invalid_result'); break
            try:
                value = json.loads(out.decode('utf-8'))
                if (type(value) is not dict or set(value) != {'stage','result','error'} or
                    value['stage'] not in ('dns','address_policy','tcp','peer','tls') or
                    value['result'] not in ('blocked','reachable') or
                    value['error'] not in ('none','unknown','gaierror','TimeoutError','SSLCertVerificationError','SSLError','ConnectionRefusedError','ConnectionResetError','PermissionError','OSError','ValueError') or
                    (value['result']=='reachable') != (value['stage']=='tls' and value['error']=='none')):
                    raise ValueError()
                result.update(value)
            except (UnicodeError, ValueError, TypeError, RecursionError):
                result.update(stage='child', error='invalid_result')
            break
    except (OSError, subprocess.SubprocessError):
        result.update(stage='child', error='unavailable')
    finally:
        if proc is not None:
            result['cleanup_verified'] = _close_owned(proc)
            if not result['cleanup_verified']:
                result.update(result='blocked', error='cleanup_uncertain')
    return result


def diagnose(cancel=None):
    cancel = cancel or threading.Event()
    checks = []
    for host in HOSTS:
        if cancel.is_set(): break
        result = probe(host, cancel); checks.append(result)
        if not result['cleanup_verified']: break
    return dict(scope='explicit_network_diagnostic', live_enabled=False, auth_checked=False,
                subscription_checked=False, production_ready=False, http_requests=0,
                direct_connection_only=True, ipv4_policy='reject any non-public or IPv6 answer',
                cancelled=cancel.is_set(), checks=checks)


def cli():
    cancel = threading.Event(); previous = {}; received = []
    def stop(signum, _frame): received.append(signum); cancel.set()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig); signal.signal(sig, stop)
    try:
        print('Явная диагностика DNS/TCP/TLS: только официальные адреса, без HTTP, входа и модели. До 27 секунд. Успех не означает готовность подписки.', file=sys.stderr)
        report = diagnose(cancel)
        print(json.dumps(report, ensure_ascii=True))
        return (128+received[0]) if received else (0 if len(report['checks'])==3 and all(x['result']=='reachable' and x['cleanup_verified'] for x in report['checks']) else 1)
    finally:
        for sig, handler in previous.items(): signal.signal(sig, handler)
