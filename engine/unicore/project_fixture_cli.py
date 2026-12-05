"""Explicit offline fixed-worker workflow; not a native/model executor."""
from dataclasses import asdict
import json
import subprocess
from .native_fixture_workflow import Cancelled, ProposalRetained, prepare_job, run_fixed_job


def run_project_fixture(args):
    job = None
    envelope = {'fixture_only': True, 'production_enabled': False, 'applied': False}
    try:
        old, new = args.find.encode('utf-8'), args.replace.encode('utf-8')
        job = prepare_job(args.project.expanduser(), args.files,
                          args.output_parent.expanduser(), {p: (old, new) for p in args.files})
        result = run_fixed_job(job)
        envelope.update(asdict(result), status='review-ready', snapshot_path=job.snapshot_path)
        code = 0
    except ProposalRetained as exc:
        envelope.update(status='cancelled' if exc.cancelled else 'blocked',
                        reason=str(exc), retained_locator=exc.retained_path,
                        retained_locator_is_ownership=False)
        code = 130 if exc.cancelled else 1
    except (Cancelled, KeyboardInterrupt):
        envelope.update(status='cancelled', reason='No review result published')
        code = 130
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        envelope.update(status='blocked', reason=str(exc))
        code = 1
    if job is not None:
        envelope['snapshot_path'] = job.snapshot_path
        envelope['snapshot_retained'] = True
    # ASCII JSON prevents terminal controls and bidi in data/paths from executing.
    print(json.dumps(envelope, ensure_ascii=True, sort_keys=True))
    return code
