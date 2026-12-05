"""Explicit filesystem-only runtime setup; never discovery, login or launch."""
import json
from pathlib import Path

FIELDS = ('docker', 'node', 'socket', 'private_parent', 'exclude_project')


def has_setup_flags(args):
    return any(getattr(args, 'setup_' + key, None) is not None for key in FIELDS)


def run_setup_cli(args):
    from .project_tools.runtime_spec import prepare_existing_runtime, RuntimeSpecError
    def failure(reason, *, partial=False):
        print(json.dumps({'runtime_setup': {'state': 'unavailable', 'reason': reason,
            'live_ready': False, 'automatic_retry': False,
            'partial_private_metadata_may_remain': partial}}, sort_keys=True))
        return 2
    if any(getattr(args, key, None) is not None for key in
           ('runtime_spec', 'runtime_profile', 'output_parent', 'config', 'state_dir')):
        return failure('incompatible_options')
    values = {key: getattr(args, 'setup_' + key, None) for key in FIELDS}
    for key, items in values.items():
        bound = 32 if key == 'exclude_project' else 1
        if type(items) is not list or not 1 <= len(items) <= bound:
            return failure('required_explicit_paths')
        for path in items:
            raw = str(path)
            if not isinstance(path, Path) or not path.is_absolute() or len(raw) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
                return failure('invalid_local_path')
    try:
        spec = prepare_existing_runtime(docker=values['docker'][0], node=values['node'][0],
            socket_path=values['socket'][0], private_parent=values['private_parent'][0],
            project_roots=values['exclude_project'])
    except (RuntimeSpecError, OSError, ValueError):
        return failure('local_setup_failed', partial=True)
    print(json.dumps({'runtime_setup': {'state': 'configured_unverified',
        'runtime_spec': str(Path(spec.home).parent / 'runtime.json'),
        'runtime_digest': spec.digest, 'auth': 'not_checked', 'live_ready': False,
        'next_action': 'claude status --runtime-spec <runtime_spec>'}}, sort_keys=True))
    return 0
