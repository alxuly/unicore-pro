"""Private SDK-host IPC to selected-file tools, never an approval authority.

The owner supplies a private socketpair and closes both real runtimes in finally.
The owner stops this loop only after SDK completion and drained callbacks before
host-only review. EOF, malformed input and ambiguity are fatal; no auto replay.
"""
import json
import select
import socket
import threading
import time
import uuid

from . import project_file_worker as worker

INPUT_LIMIT = 128 * 1024
OUTPUT_LIMIT = 256 * 1024
REQUEST_LIMIT = 256
TOOLS = {'Read': 'read_text', 'Edit': 'replace_text', 'Write': 'write_text'}

class ChannelError(ValueError):
    pass


def valid_uuid(value):
    if type(value) is not str:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


class ProjectToolsChannel:
    def __init__(self, session, connection, session_id):
        if not valid_uuid(session_id):
            raise ChannelError('invalid session identity')
        if not isinstance(connection, socket.socket):
            raise ChannelError('private socket required')
        self.session = session
        self.connection = connection
        self.session_id = session_id
        self.seen = set()
        self.buffer = b''
        self.failed = False
        self.serial = threading.Lock()
        self.connection.setblocking(False)

    def _fail(self, reason):
        self.failed = True
        self.session.cancel.set()
        raise ChannelError(reason)

    def _ensure(self):
        if self.failed or self.session.cancel.is_set() or self.session.poisoned:
            self._fail('channel stopped or uncertain')

    def _guard_peer(self):
        self._ensure()
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
            if ready:
                # EOF or additional inbound bytes both violate an active call.
                self.connection.recv(1, socket.MSG_PEEK)
                self._fail('peer ended or pipelined request')
        except BlockingIOError:
            return
        except ChannelError:
            raise
        except Exception:
            self._fail('peer unavailable')

    def _watch_peer(self, stop):
        while not stop.wait(.01):
            try:
                self._guard_peer()
            except ChannelError:
                return

    def _dispatch(self, raw):
        self._ensure()
        if type(raw) is not bytes or not raw or len(raw) > INPUT_LIMIT:
            self._fail('request frame limit')
        try:
            request = worker.decode_json(raw.decode("utf-8", errors="strict"))
            if (type(request) is not dict or
                set(request) != {'type', 'session_id', 'request_id', 'tool', 'arguments'} or
                request['type'] != 'project_tool' or
                request['session_id'] != self.session_id or
                not valid_uuid(request['request_id']) or
                type(request['tool']) is not str or request['tool'] not in TOOLS or
                type(request['arguments']) is not dict):
                raise ValueError()
            worker.validate_call(TOOLS[request['tool']], request['arguments'])
        except Exception:
            self._fail('invalid request envelope')
        rid = request['request_id']
        if rid in self.seen or len(self.seen) >= REQUEST_LIMIT:
            self._fail('duplicate or exhausted request identity')
        # Consume identity before approval or execution. No replay after any outcome.
        self.seen.add(rid)
        response = {'type': 'project_tool_result', 'session_id': self.session_id,
                    'request_id': rid}
        stop = threading.Event()
        watcher = threading.Thread(target=self._watch_peer, args=(stop,), daemon=True)
        watcher.start()
        try:
            result = self.session.call(TOOLS[request['tool']], request['arguments'],
                                       dispatch_guard=self._guard_peer)
        except Exception:
            uncertain = bool(self.session.poisoned or self.session.cancel.is_set())
            response.update(ok=False, error='request_denied_or_failed', uncertain=uncertain)
            if uncertain:
                self.failed = True
                self.session.cancel.set()
        else:
            response.update(ok=True, result=result)
        finally:
            stop.set()
            watcher.join(.5)
            if watcher.is_alive():
                self._fail('peer monitor cleanup uncertain')
        if response['ok']:
            self._guard_peer()
        try:
            encoded = json.dumps(response, ensure_ascii=True, allow_nan=False,
                                 separators=(',', ':')).encode() + b'\n'
        except Exception:
            self._fail('invalid response encoding')
        if len(encoded) > OUTPUT_LIMIT:
            self._fail('response frame limit')
        return encoded

    def serve_once(self, wait_timeout=0.1):
        """Run at most one approved tool call; return False when no frame arrives.

        The completion owner must not close the socket while review is intended.
        No exception text from tools, model or the host is returned to the SDK.
        """
        if type(wait_timeout) not in (float, int) or not 0 <= wait_timeout <= 1:
            raise ChannelError('invalid wait timeout')
        if not self.serial.acquire(blocking=False):
            self._fail('concurrent bridge invocation')
        try:
            self._ensure()
            deadline = None
            while b'\n' not in self.buffer:
                self._ensure()
                timeout = wait_timeout if deadline is None else min(.1, max(0, deadline-time.monotonic()))
                try:
                    readable, _, _ = select.select([self.connection], [], [], timeout)
                except Exception:
                    self._fail('channel unavailable')
                if not readable:
                    if deadline is None:
                        return False
                    if time.monotonic() >= deadline:
                        self._fail('partial request expired')
                    continue
                try:
                    chunk = self.connection.recv(min(16384, INPUT_LIMIT + 1 - len(self.buffer)))
                except BlockingIOError:
                    continue
                except Exception:
                    self._fail('channel read failed')
                if not chunk:
                    self._fail('unexpected channel EOF')
                if deadline is None:
                    deadline = time.monotonic() + 5
                self.buffer += chunk
                if len(self.buffer) > INPUT_LIMIT:
                    self._fail('request frame limit')
            raw, self.buffer = self.buffer.split(b'\n', 1)
            # A second frame already buffered violates the one-in-flight contract.
            if self.buffer:
                self._fail('pipelined request refused')
            response = self._dispatch(raw)
            deadline = time.monotonic() + 5
            while response:
                if not self.failed:
                    self._ensure()
                if time.monotonic() >= deadline:
                    self._fail('response delivery uncertain')
                try:
                    _, writable, _ = select.select([], [self.connection], [], .1)
                    if not writable:
                        continue
                    sent = self.connection.send(response)
                except BlockingIOError:
                    continue
                except Exception:
                    self._fail('response delivery uncertain')
                if sent <= 0:
                    self._fail('response delivery uncertain')
                response = response[sent:]
            return True
        finally:
            self.serial.release()

    def close(self):
        """Cancel pending work; the trusted owner still owes runtime cleanup."""
        self.failed = True
        self.session.cancel.set()
        self.connection.close()

    def finish(self):
        """Trusted owner only, after successful SDK completion and drained calls.

        Closes idle IPC without cancelling the session, so host-only review may
        run. This is not exposed to the SDK/model protocol or inferred from EOF.
        """
        if not self.serial.acquire(blocking=False):
            self.close()
            raise ChannelError('finish while active')
        try:
            self._guard_peer()
            self.failed = True
            self.connection.close()
        finally:
            self.serial.release()
