"""Fixed offline byte transformation. NOT a sandbox for untrusted code."""
import base64
import json
import sys

MAX = 1048576

def decode(value):
    if type(value) is not str: raise ValueError('invalid bytes')
    data = base64.b64decode(value,validate=True)
    if len(data)>65536: raise ValueError('file limit')
    return data

def main():
    raw = sys.stdin.buffer.read(MAX+1)
    if len(raw)>MAX: raise ValueError('input limit')
    items = json.loads(raw)
    if type(items) is not list or not 0<len(items)<=16: raise ValueError('count')
    output=[]
    total=0
    for item in items:
        if type(item) is not dict or set(item)!={'data','old','new'}: raise ValueError('schema')
        data,old,new = (decode(item[k]) for k in ('data','old','new'))
        if not old or data.count(old)!=1: raise ValueError('match')
        result=data.replace(old,new,1)
        total+=len(result)
        if len(result)>65536 or total>262144: raise ValueError('output limit')
        output.append(base64.b64encode(result).decode('ascii'))
    sys.stdout.write(json.dumps(output,separators=(',',':')))

if __name__=='__main__':
    try: main()
    except Exception:
        sys.stderr.write('fixed fixture rejected input\n')
        sys.exit(2)
