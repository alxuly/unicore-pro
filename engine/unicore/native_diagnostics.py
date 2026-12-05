"""Explicit native diagnostic entrypoint. No login, tasks or model prompt path."""
from . import platform_compat
import json
import os
import stat
from pathlib import Path
from .claude_sdk_container import NativeContainerSpec, ContainerClaudeExecutor


def load_runtime(path):
    fd=os.open(Path(path),os.O_RDONLY|platform_compat.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        st=os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=platform_compat.getuid() or st.st_mode & 0o077 or st.st_size>8192:
            raise ValueError('Native runtime config must be private, owned and bounded')
        data=json.load(stream)
    required={'image','socket','config_volume','docker_config','state_dir','docker','node'}
    if not isinstance(data,dict) or set(data)!=required:
        raise ValueError('Native runtime config fields do not match the diagnostic contract')
    spec=NativeContainerSpec(**data);spec.validate();return spec


def run_native_diagnostics(args):
    adapter=ContainerClaudeExecutor(load_runtime(args.runtime))
    # Recovery belongs to this native runtime startup, not every ordinary chat.
    # This only removes owned interrupted containers; no task is restarted.
    recovery=adapter.startup_recovery()
    output={'production_enabled':False,'recovery':recovery}
    if any(x['status']!='retired' for x in recovery):
        output['status']='blocked';output['reason']='Native recovery has active, foreign or uncertain attempts'
        print(json.dumps(output,ensure_ascii=True));return 1
    if args.check=='recover':
        output['status']='ok';print(json.dumps(output,ensure_ascii=True));return 0
    result=adapter.diagnose(args.check)
    output.update(status=result['status'],diagnostic=result)
    print(json.dumps(output,ensure_ascii=True))
    return 0 if result['status']=='ok' and result['cleanup_confirmed'] else 1
