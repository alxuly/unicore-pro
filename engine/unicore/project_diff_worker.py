"""Fixed isolated app worker entry. Reads one bounded request; never project code."""
import json,signal,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from unicore.project_diff import execute,DiffError,interrupt

def interrupted(signum,frame):interrupt()


def main():
    signal.signal(signal.SIGTERM,interrupted)
    try:
        raw=sys.stdin.buffer.read(65537)
        if len(raw)>65536:raise DiffError('bound')
        request=json.loads(raw.decode('utf-8'));result=execute(request)
        output=json.dumps({'ok':True,'result':result},ensure_ascii=False).encode('utf-8')
        if len(output)>4*1024*1024:raise DiffError('bound')
        sys.stdout.buffer.write(output);sys.stdout.buffer.flush()
    except BaseException:
        # No paths, contents, arbitrary stderr or exception representation.
        sys.stdout.write('{"ok":false}');sys.stdout.flush();raise SystemExit(1)


if __name__=='__main__':
    main()
