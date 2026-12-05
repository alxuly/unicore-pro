"""Owned approval socket; watch peer EOF while the broker awaits a decision.

One request in flight. Extra data while pending closes the channel rather than
multiplexing the legacy broker. Native/model stdout is never an input here.
"""
import json
import select
import socket
import threading
from .approval_controller import _pairs


def serve_approval_socket(sock, relay, cancel):
    sock.settimeout(.05)
    buffer=b''
    worker=None
    try:
        while not cancel.is_set():
            try:chunk=sock.recv(4096)
            except socket.timeout:continue
            if not chunk:return
            buffer+=chunk
            if len(buffer)>65536:return
            if b'\n' not in buffer:continue
            line,buffer=buffer.split(b'\n',1)
            if buffer:return  # no pipelining or concurrent requests
            frame=json.loads(line,object_pairs_hook=_pairs)
            result={}
            done=threading.Event()
            def handle():
                try:result['decision']=relay.handle(frame,cancel)
                except Exception:result['decision']=None
                finally:done.set()
            worker=threading.Thread(target=handle,name='unicore-approval-request',daemon=True)
            worker.start()
            while not done.is_set():
                if cancel.is_set():return
                if select.select([sock],[],[],.02)[0]:
                    # EOF OR any extra data before response terminates the owned
                    # channel. This is a monitor, not a second protocol reader.
                    sock.recv(1)
                    return
            # Check queued EOF/extra data again before releasing a decision.
            if cancel.is_set():return
            if select.select([sock],[],[],0)[0]:
                sock.recv(1)
                return
            decision=result.get('decision')
            if decision is None:return
            sock.sendall(json.dumps(decision,allow_nan=False).encode()+b'\n')
            worker.join()
            worker=None
    except (OSError,ValueError,TypeError,RecursionError):
        pass
    finally:
        # Revocation is visible to relay.approve before waiting for broker exit.
        relay.close()
        sock.close()
        if worker:worker.join(5)
