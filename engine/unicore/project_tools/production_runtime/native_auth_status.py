"""Explicit native status for an existing owned production profile, never login.

Raw native JSON/stderr stays inside the credential boundary. A reported login
is not entitlement, successful refresh, billing approval or live readiness.
The container has no network. No host credential/config fallback is supported.
"""
import json
import os
from pathlib import Path
import selectors
import subprocess
import time

class AuthStatusError(RuntimeError):
    pass

class AuthStatusCleanupUncertain(AuthStatusError):
    pass

# Fixed trusted program executed inside the already verified auth container.
# No model input, host account information, executable override or command string
# is interpolated into this program. Parent receives only the fixed report schema.
NATIVE_STATUS_WRAPPER = r'''
import json,os,selectors,subprocess,time
METHODS={'none','claude.ai','oauth_token','api_key','api_key_helper','third_party'}
def pairs(rows):
 out={}
 for k,v in rows:
  if k in out:raise ValueError('duplicate')
  out[k]=v
 return out
def report(state='unavailable',method='none',checked=False,verified=False,reason='native_status_invalid'):
 return dict(state=state,auth_method=method,auth_checked=checked,configuration_verified=verified,
             entitlement_verified=False,live_ready=False,reason=reason)
def parse(raw,rc):
 value=json.loads(raw.decode('utf8'),object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
 if type(value)is not dict or len(value)>32 or value.get('configDirectory')!='/auth':return report()
 logged=value.get('loggedIn');method=value.get('authMethod')
 if type(logged)is not bool or type(method)is not str or method not in METHODS:return report()
 if rc==1 and logged is False and method=='none':return report('signed_out',method,True,True,'none')
 if rc==0 and logged is True and method!='none':
  return report('native_reported_login' if method=='claude.ai' else 'unsupported_method',method,True,True,'none')
 return report()
p=None;sel=None;out=bytearray();err=0;value=report()
try:
 env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/home/unicore','CLAUDE_CONFIG_DIR':'/auth',
      'ENABLE_CLAUDEAI_MCP_SERVERS':'false','CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC':'1'}
 args=['/usr/local/bin/claude','--setting-sources','','--settings','{"disableAllHooks":true}',
       'auth','status','--json']
 p=subprocess.Popen(args,env=env,cwd='/workspace',stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 sel=selectors.DefaultSelector();sel.register(p.stdout,selectors.EVENT_READ,'out');sel.register(p.stderr,selectors.EVENT_READ,'err')
 deadline=time.monotonic()+10
 while sel.get_map():
  if time.monotonic()>=deadline:raise TimeoutError()
  for key,_ in sel.select(.05):
   chunk=os.read(key.fileobj.fileno(),4096)
   if not chunk:sel.unregister(key.fileobj);continue
   if key.data=='out':
    if len(out)+len(chunk)>16384:raise OverflowError()
    out.extend(chunk)
   else:
    err+=len(chunk)
    if err>8192:raise OverflowError()
 rc=p.wait(timeout=max(.01,deadline-time.monotonic()));value=parse(bytes(out),rc)
except (TimeoutError,subprocess.TimeoutExpired):value=report(reason='native_timeout')
except OverflowError:value=report(reason='native_output_limit')
except (OSError,ValueError,TypeError,UnicodeError,RecursionError):value=report()
finally:
 if sel is not None:sel.close()
 if p is not None:
  try:
   if p.poll() is None:
    p.terminate()
    try:p.wait(timeout=1)
    except subprocess.TimeoutExpired:p.kill();p.wait(timeout=1)
  except (OSError,subprocess.TimeoutExpired):value=report(reason='native_cleanup_uncertain')
  for stream in (p.stdout,p.stderr):
   if stream is not None:stream.close()
print(json.dumps(value,sort_keys=True,separators=(',',':')))
'''


def _pairs(rows):
    out = {}
    for key, value in rows:
        if key in out:
            raise ValueError('duplicate status field')
        out[key] = value
    return out


def validate_report(raw):
    """Accept only sanitized boundary output, never pass arbitrary fields to UI."""
    try:
        if type(raw) is not bytes or len(raw) > 2048:
            raise ValueError()
        value = json.loads(raw.decode('utf8'), object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if type(value) is not dict or set(value) != {'state', 'auth_method', 'auth_checked',
                'configuration_verified', 'entitlement_verified', 'live_ready', 'reason'}:
            raise ValueError()
        if value['entitlement_verified'] is not False or value['live_ready'] is not False:
            raise ValueError()
        if type(value['auth_checked']) is not bool or type(value['configuration_verified']) is not bool:
            raise ValueError()
        state, method, reason = value['state'], value['auth_method'], value['reason']
        if not all(type(x) is str for x in (state, method, reason)):
            raise ValueError()
        if state == 'signed_out':
            valid = method == 'none' and reason == 'none' and value['auth_checked'] and value['configuration_verified']
        elif state == 'native_reported_login':
            valid = method == 'claude.ai' and reason == 'none' and value['auth_checked'] and value['configuration_verified']
        elif state == 'unsupported_method':
            valid = method in {'oauth_token', 'api_key', 'api_key_helper', 'third_party'} and reason == 'none' and value['auth_checked'] and value['configuration_verified']
        elif state == 'unavailable':
            valid = method == 'none' and not value['auth_checked'] and not value['configuration_verified'] and reason in {
                'native_status_invalid', 'native_timeout', 'native_output_limit', 'native_cleanup_uncertain'}
        else:
            valid = False
        if not valid:
            raise ValueError()
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise AuthStatusError('native status report rejected') from None


def _read_client(proc, cancel):
    sel = selectors.DefaultSelector()
    out = bytearray(); err = 0
    try:
        sel.register(proc.stdout, selectors.EVENT_READ, 'out')
        sel.register(proc.stderr, selectors.EVENT_READ, 'err')
        deadline = time.monotonic() + 15
        while sel.get_map():
            if cancel.is_set():
                raise AuthStatusError('status cancelled')
            if time.monotonic() >= deadline:
                raise AuthStatusError('status deadline')
            for key, _ in sel.select(.05):
                chunk = os.read(key.fileobj.fileno(), 4096)
                if not chunk:
                    sel.unregister(key.fileobj); continue
                if key.data == 'out':
                    if len(out) + len(chunk) > 2048:
                        raise AuthStatusError('status output bound')
                    out.extend(chunk)
                else:
                    err += len(chunk)
                    if err > 8192:
                        raise AuthStatusError('status error output bound')
        if proc.wait(timeout=max(.01, deadline - time.monotonic())) != 0:
            raise AuthStatusError('native status process unavailable')
        return validate_report(bytes(out))
    finally:
        sel.close()


def _close_client(proc):
    if proc is None:
        return True
    ok = True
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill(); proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try: stream.close()
            except OSError: ok = False
    return ok


def probe_owned_profile(runtime, profile_root, cancel):
    """No profile creation. Explicit caller action; no model, login or network.

    Startup cancellation is checked between bounded lifecycle stages. Owned
    container cleanup, including exec descendants, is required before any result.
    """
    from unicore.project_tools.runtime_spec import RuntimeSpec
    from .auth_lifecycle import Profile, Controller, private_read
    if type(runtime) is not RuntimeSpec:
        raise AuthStatusError('explicit verified runtime required; no fallback')
    root = Path(profile_root)
    if not root.is_absolute() or root.resolve() != root:
        raise AuthStatusError('canonical existing profile required')
    # Before constructing the journal, ensure this really is an existing profile.
    # Do not create a replacement auth profile when a path or login is missing.
    private_read(root / 'profile.json')
    runtime.validate_for_execution()
    if cancel.is_set():
        raise AuthStatusError('status cancelled')
    profile = Profile(root, policy_kind='production', runtime=runtime)
    native = None
    proc = None
    try:
        native = Controller(profile, 'native')
        if cancel.is_set():
            raise AuthStatusError('status cancelled')
        cid = native.start()
        if cancel.is_set():
            raise AuthStatusError('status cancelled')
        record = profile.journal.read(native.attempt, 'controller')
        if native.inspect_owned(record) != cid:
            raise AuthStatusError('owned native identity not confirmed')
        runtime.validate_for_execution()
        env_args = ['PATH=/usr/local/bin:/usr/bin:/bin', 'HOME=/home/unicore', 'CLAUDE_CONFIG_DIR=/auth']
        proc = subprocess.Popen([os.fspath(runtime.docker), '--host', runtime.socket,
                                 'exec', cid, '/usr/bin/env', '-i', *env_args,
                                 'python3', '-I', '-u', '-c', NATIVE_STATUS_WRAPPER],
                                env=runtime.env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = _read_client(proc, cancel)
    finally:
        # Cleanup steps are independent. A client/stream exception must never
        # skip container retirement or leak the parent journal descriptor.
        try: client_ok = _close_client(proc) is True
        except BaseException: client_ok = False
        try: native_ok = native is None or native.close() is True
        except BaseException: native_ok = False
        try:
            profile.journal.close()
            journal_ok = True
        except BaseException:
            journal_ok = False
        if not client_ok or not native_ok or not journal_ok:
            raise AuthStatusCleanupUncertain('native status cleanup not verified; no automatic retry') from None
    result.update(cleanup_verified=True, profile_runtime_verified=True,
                  scope='owned-native-auth-status-network-none')
    return result


def run_cli(args):
    import signal
    import sys
    import threading
    cancel = threading.Event(); received = []; previous = {}
    if getattr(args, 'runtime_spec', None) is None or getattr(args, 'runtime_profile', None) is None:
        print('Нужны явные --runtime-spec и --runtime-profile для собственного изолированного профиля. Вход не запускается.', file=sys.stderr)
        return 2
    def stop(signum, frame):
        received.append(signum); cancel.set()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig); signal.signal(sig, stop)
    try:
        from unicore.project_tools.runtime_spec import load_runtime_spec
        runtime = load_runtime_spec(args.runtime_spec)
        result = probe_owned_profile(runtime, args.runtime_profile, cancel)
        if cancel.is_set():
            result = {'state': 'cancelled', 'live_ready': False, 'cleanup_verified': True}
        print(json.dumps({'native_auth_status': result}, sort_keys=True, ensure_ascii=True))
        if received:
            return 128 + received[0]
        return 0 if result['state'] == 'native_reported_login' else 1
    except AuthStatusCleanupUncertain:
        print(json.dumps({'native_auth_status': {'state': 'cleanup_uncertain', 'live_ready': False,
              'automatic_retry': False}}))
        return 128 + received[0] if received else 3
    except (AuthStatusError, ImportError, OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({'native_auth_status': {'state': 'cancelled' if cancel.is_set() else 'unavailable',
              'live_ready': False, 'auth_checked': False, 'automatic_fallback': False}}))
        return 128 + received[0] if received else 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
