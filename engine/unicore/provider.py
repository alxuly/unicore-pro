"""One bounded streaming request; protocol failures never return partial tools."""
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPConnection, HTTPSConnection
import json
import os
import re
import socket
import threading
import time
import weakref
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from .config import ModelProfile, is_loopback


MAX_LINE_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_TEXT_CHARS = 2 * 1024 * 1024
MAX_TOOL_ARGUMENT_CHARS = 1024 * 1024
MAX_TOOL_CALLS = 32


class ProviderError(RuntimeError):
    """A sanitized request, protocol or cancellation failure. No implicit retry.

    ``refused``/``status`` describe an HTTP status that normally means "not processed". They only
    inform the message: the journal still keeps the outcome unknown (an intermediary may answer 4xx
    after forwarding)."""

    def __init__(self, message, *, refused=False, status=None, retry_after=None, connection=False):
        super().__init__(message)
        self.refused = refused is True
        self.status = status
        self.retry_after = retry_after
        self.connection = connection is True
        self.attempts = 1


# Automatic retry of a model request that the server refused before any reply was streamed (rate limit, overload,
# gateway errors) or that could not connect. A model request has no side effects outside the session, so sending it
# again is safe; a request that already streamed text is never repeated.
RETRY_STATUSES = frozenset((408, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529))
RETRY_DELAYS = (2, 4, 8, 15, 30)          # seconds between attempts; Retry-After from the server wins (≤ 60 s)
CONNECTION_RETRIES = 2
RETRY_LISTENER = None                     # callable(text): the interface shows "повтор через N с"
# 2.12 «если модель не отвечает — через 15 с, потом 30, минута, 5, 10, 30 минут (с момента падения)»: /settings →
# «Если модель не отвечает». Moments after the first failure; 'quick' is the old short series.
PATIENT = (15, 30, 60, 300, 600, 1800)


def _retry_mode():
    forced = os.environ.get('UNICORE_RETRY', '')          # tests, scripts: quick / off / patient
    if forced in ('patient', 'quick', 'off'):
        return forced
    try:
        from . import runtime_settings
        return runtime_settings.get('retry') or 'patient'
    except Exception:  # noqa: BLE001 - settings unreadable: the default
        return 'patient'


def _retry_after(error):
    try:
        value = error.headers.get('Retry-After') if error.headers is not None else None
        seconds = float(value) if value is not None else None
    except (TypeError, ValueError, AttributeError):
        return None
    return min(60.0, max(0.0, seconds)) if seconds is not None else None


TEMPLATE_ERROR = re.compile(r'template|jinja|chat_template|enable_thinking|reasoning|raise_exception|'
                            r'tool call|unexpected .* role|roles must alternate', re.IGNORECASE)


def retry_delay(exc, attempt, streamed, since=None):
    """Seconds to wait before attempt+1, or None when the failure must not be retried. since: seconds from the
    first failure of this request (the patient series counts from it)."""
    if streamed or not isinstance(exc, ProviderError):
        return None
    if exc.status == 500 and TEMPLATE_ERROR.search(str(exc)):
        # 6.12 (review): a 500 from the chat template (llama.cpp: a reasoning level it does not know, a tool call it
        # cannot render) repeats the same way every time — once more at most, not for half an hour
        return RETRY_DELAYS[0] if attempt < 1 else None
    mode = _retry_mode()
    if mode == 'off':
        return None
    if mode == 'patient':
        if not (exc.status in RETRY_STATUSES or exc.connection) or attempt >= len(PATIENT):
            return None
        wait = PATIENT[attempt] - (since or 0.0)
        if exc.retry_after is not None:
            wait = max(wait, exc.retry_after)
        return max(1.0, wait)
    if exc.status in RETRY_STATUSES and attempt < len(RETRY_DELAYS):
        return exc.retry_after if exc.retry_after is not None else RETRY_DELAYS[attempt]
    if exc.connection and attempt < CONNECTION_RETRIES:
        return RETRY_DELAYS[attempt]
    return None


# HTTP statuses that state the request was not processed. 408/409/499 and 5xx stay unknown.
REFUSED_STATUSES = frozenset((400, 401, 402, 403, 404, 405, 413, 415, 422, 429))
_STATUS_HINTS = {
    400: 'запрос отклонён сервером (400)', 401: 'ключ не принят (401)', 402: 'нет оплаты/квоты (402)',
    403: 'доступ запрещён (403)', 404: 'модель или адрес не найдены (404)', 405: 'метод не поддержан (405)',
    410: 'модель снята с обслуживания (410)',
    413: 'запрос слишком большой (413)', 415: 'формат не поддержан (415)', 422: 'параметры не приняты (422)',
    429: 'лимит запросов (429)'}


def _printable(value, limit=160):
    text = value if isinstance(value, str) else repr(value)
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    return ' '.join(text.split())[:limit]


def _error_detail(error):
    """A short, printable description from a JSON error body; never headers, never request data."""
    try:
        raw = error.read(4096)
    except Exception:  # noqa: BLE001 - a broken error body must not hide the status
        return ''
    try:
        data = json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        return ''
    if isinstance(data, dict):
        inner = data.get('error')
        for source in (inner if isinstance(inner, dict) else {}, data):
            for key in ('message', 'detail', 'title'):
                if isinstance(source.get(key), str) and source[key].strip():
                    return _printable(source[key])
        if isinstance(inner, str):
            return _printable(inner)
    return ''


class _RequestTransport:
    """Interrupt only this request's connected socket, never retry a buffered read.

    DNS/connect/TLS/proxy negotiation before registration retain normal timeouts.
    This watcher performs no model work and invokes no user callbacks.
    """
    def __init__(self, cancel):
        self.cancel = cancel
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.sock = None
        self.shutdown_failed = False
        self.thread = threading.Thread(target=self._watch, name='unicore-request-cancel')

    def start(self):
        self.thread.start()

    def register(self, sock):
        with self.lock:
            if self.stopped.is_set() or self.sock is not None:
                raise ProviderError('Request transport registration is no longer available')
            # Keep a private non-inheritable descriptor until the watcher joins.
            # urllib may close its original concurrently; this duplicate's lifetime
            # is exclusively ours. Module-level dup also accepts TLS socket fds.
            duplicate = socket.dup(sock.fileno())
            try:
                owned = socket.socket(fileno=duplicate)
            except BaseException:
                socket.close(duplicate)
                raise
            self.sock = owned
            self.original = sock      # Windows: a shutdown of the WSADuplicateSocket copy did not always wake the read
            if self.cancel.is_set():
                self._interrupt()
                raise ProviderError('Provider request cancelled')

    def _interrupt(self):
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                # Failed shutdown retains ordinary socket timeout; never reconnect.
                self.shutdown_failed = True
            original = getattr(self, 'original', None)
            if original is not None and os.name == 'nt':
                try:
                    # the socket urllib reads from, as well; the plain socket method: SSLSocket.shutdown would drop
                    # its TLS object under the reading thread
                    socket.socket.shutdown(original, socket.SHUT_RDWR)
                except (OSError, ValueError, TypeError):
                    pass

    def _watch(self):
        while not self.stopped.wait(.025):
            if self.cancel.is_set():
                with self.lock:
                    self._interrupt()
                return

    def stop(self):
        self.stopped.set()
        self.thread.join()
        with self.lock:
            if self.sock is not None:
                owned, self.sock = self.sock, None
                owned.close()

    CONNECT_TIMEOUT = 20.0      # a TCP connect that takes longer is a dead address, not a slow model

    def open_socket(self, address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kwargs):
        """socket.create_connection that a stop interrupts at once and that gives up on a dead address in seconds.

        The connect ran inside the request thread with the whole request timeout: a server saved under an address
        that no longer answers kept «думает» for minutes, and Esc / Ctrl-C / /stop waited for it (27.11). The
        connect now runs in a helper thread; a stop abandons it (the helper closes its own socket when it returns).
        """
        create = socket.create_connection
        numeric = isinstance(timeout, (int, float))
        limit = min(timeout, self.CONNECT_TIMEOUT) if numeric else self.CONNECT_TIMEOUT
        box, done, guard = {}, threading.Event(), threading.Lock()

        def work():
            try:
                sock = create(address, limit, source_address, **kwargs)
            except BaseException as error:     # noqa: BLE001 - handed to the request thread below
                box['error'] = error
                done.set()
                return
            with guard:
                if box.get('abandoned'):
                    sock.close()
                    return
                box['sock'] = sock
            done.set()

        threading.Thread(target=work, name='unicore-connect', daemon=True).start()
        while not done.wait(.05):
            if self.cancel.is_set():
                with guard:
                    if 'sock' not in box:
                        box['abandoned'] = True
                if box.get('abandoned'):
                    raise OSError('Provider request cancelled')     # urllib wraps it; the caller reports the stop
        if 'error' in box:
            raise box['error']
        sock = box['sock']
        sock.settimeout(timeout if numeric else None)      # the read timeout of the request, not the connect limit
        return sock

    def connection(self, cls):
        owner = self
        class OwnedConnection(cls):
            def connect(self):
                self._create_connection = owner.open_socket
                super().connect()
                try:
                    owner.register(self.sock)
                except BaseException:
                    self.close()
                    raise
        return OwnedConnection


class _OwnedHTTPHandler(HTTPHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def http_open(self, request):
        return self.do_open(self.owner.connection(HTTPConnection), request)


class _OwnedHTTPSHandler(HTTPSHandler):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner

    def https_open(self, request):
        return self.do_open(self.owner.connection(HTTPSConnection), request,
                            context=self._context)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class Completion:
    content: str
    tool_calls: tuple = ()
    usage: dict = field(default_factory=dict)
    reasoning: str = ''          # the reasoning before tool calls: given back to the model inside this turn (engine)


class _RejectRedirects(HTTPRedirectHandler):
    def http_error_302(self, request, fp, code, msg, headers):
        fp.close()
        raise ProviderError('Endpoint redirected the request; redirects are disabled')

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _json(value):
    def reject_constant(_):
        raise ValueError('nonfinite JSON number')
    try:
        return json.loads(value, parse_constant=reject_constant)
    except (ValueError, TypeError, RecursionError):
        raise ProviderError('Malformed JSON in provider response') from None


class _Assembly:
    def __init__(self, on_text):
        self.on_text = on_text
        self.on_thought = getattr(on_text, 'on_thought', None)     # the model's reasoning, shown live; never stored
        self.text = []
        self.text_length = 0
        self.tools = {}
        self.finish = None
        self.usage = {}
        self.reasoning_chars = 0
        self.reasoning = []          # kept only for a reply that has nothing else (completion())
        self.timings = None          # llama.cpp's own speed report (model_speed.py)
        self.first = None            # monotonic time of the first streamed piece

    def accept(self, payload):
        if not isinstance(payload, dict) or 'error' in payload:
            raise ProviderError('Endpoint returned an invalid response or protocol error')
        if self.first is None:
            self.first = time.monotonic()
        if isinstance(payload.get('timings'), dict):
            self.timings = payload['timings']
        usage = payload.get('usage')
        if usage is not None:
            if not isinstance(usage, dict):
                raise ProviderError('Invalid usage data in provider response')
            self.usage = usage
        choices = payload.get('choices')
        if not isinstance(choices, list):
            raise ProviderError('Missing or invalid choices in provider response')
        if not choices:
            if usage is None:
                raise ProviderError('Empty provider choices without usage')
            return
        if len(choices) != 1 or not isinstance(choices[0], dict) or choices[0].get('index') != 0:
            raise ProviderError('Expected one choice with index zero')
        choice = choices[0]
        delta = choice.get('delta')
        if not isinstance(delta, dict):
            raise ProviderError('Invalid streamed response delta')
        if self.finish is not None:
            raise ProviderError('Provider sent a choice after its finish marker')
        # OpenAI sends role once; SGLang before 2026-11-10 sends "role": null in every later chunk.
        if delta.get('role') not in (None, 'assistant'):
            raise ProviderError('Provider did not produce an assistant completion (delta.role=' + _printable(delta.get('role'), 24) + ')')
        if delta.get('refusal'):
            raise ProviderError('Provider refused the request (delta.refusal)')
        for name in ('reasoning_content', 'reasoning'):
            thought = delta.get(name)
            if isinstance(thought, str) and thought:
                self.reasoning_chars += len(thought)
                if self.reasoning_chars <= MAX_TEXT_CHARS:
                    self.reasoning.append(thought)
                if self.on_thought is not None:
                    try:
                        self.on_thought(thought)
                    except Exception:  # noqa: BLE001 - showing thoughts must never break the answer
                        pass
                break                                   # some servers send the same text under both names
        content = delta.get('content')
        if content is not None:
            if not isinstance(content, str):
                raise ProviderError('Invalid streamed content')
            self.text_length += len(content)
            if self.text_length > MAX_TEXT_CHARS:
                raise ProviderError('Provider content exceeded the size limit')
            self.text.append(content)
            if content and self.on_text is not None:
                self.on_text(content)
        if 'function_call' in delta:
            raise ProviderError('Legacy function_call responses are unsupported; use tool_calls')
        calls = delta.get('tool_calls')
        if calls is not None:
            if not isinstance(calls, list):
                raise ProviderError('Invalid streamed tool calls')
            for call in calls:
                self._tool_delta(call)
        finish = choice.get('finish_reason')
        if finish is not None:
            if finish == 'length':
                cut = ProviderError('Provider completion was truncated by max_output (finish_reason=length'
                                    + (', reasoning used ' + str(self.reasoning_chars) + ' chars' if self.reasoning_chars else '') + ')')
                cut.partial = ''.join(self.text)[-20000:]    # what came before the cut: the turn goes on from it
                raise cut
            if finish not in ('stop', 'tool_calls'):
                raise ProviderError('Provider completion was filtered or unsupported (finish_reason=' + _printable(finish, 24) + ')')
            self.finish = finish

    def _tool_delta(self, call):
        if not isinstance(call, dict):
            raise ProviderError('Invalid tool delta')
        index = call.get('index')
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < MAX_TOOL_CALLS:
            raise ProviderError('Invalid tool call index or too many tool calls')
        # SGLang (before 2026-11-10) serializes absent fields as null: argument deltas carry
        # "id": null and "function": {"name": null}. null means "not in this delta".
        if call.get('type') not in (None, 'function'):
            raise ProviderError('Unsupported tool call type')
        tool = self.tools.setdefault(index, {'id': '', 'name': '', 'arguments': ''})
        if call.get('id') is not None:
            if not isinstance(call['id'], str):
                raise ProviderError('Invalid tool call ID')
            # Some servers repeat the whole id in every delta; append only real fragments.
            if call['id'] != tool['id']:
                tool['id'] += call['id']
        function = call.get('function')
        if function is None:
            function = {}
        if not isinstance(function, dict):
            raise ProviderError('Invalid tool function delta')
        name = function.get('name')
        if name is not None:
            if not isinstance(name, str):
                raise ProviderError('Invalid tool function fields')
            if name != tool['name']:
                tool['name'] += name
        arguments = function.get('arguments')
        if arguments is not None:
            if isinstance(arguments, dict) and not tool['arguments']:
                arguments = json.dumps(arguments, ensure_ascii=False)  # SGLang may send a parsed object
            if not isinstance(arguments, str):
                raise ProviderError('Invalid tool function fields')
            tool['arguments'] += arguments
        if len(tool['id']) > 256 or len(tool['name']) > 64 or len(tool['arguments']) > MAX_TOOL_ARGUMENT_CHARS:
            raise ProviderError('Tool call exceeded the size limit')

    def completion(self):
        if self.finish is None:
            raise ProviderError('Stream ended without a completion finish marker')
        if bool(self.tools) != (self.finish == 'tool_calls'):
            raise ProviderError('Tool calls do not match the completion finish marker')
        calls = []
        ids = set()
        if sorted(self.tools) != list(range(len(self.tools))):
            raise ProviderError('Tool call indexes are incomplete')
        for index in sorted(self.tools):
            tool = self.tools[index]
            if not tool['id'] or any(ord(c) < 32 for c in tool['id']) or tool['id'] in ids:
                raise ProviderError('Tool calls require unique, nonempty IDs')
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', tool['name']):
                raise ProviderError('Tool call function name is invalid')
            if not isinstance(_json(tool['arguments']), dict):
                raise ProviderError('Tool call arguments must be a complete JSON object')
            ids.add(tool['id'])
            calls.append(ToolCall(tool['id'], tool['name'], tool['arguments']))
        text = ''.join(self.text)
        if not calls and not text.strip() and self.reasoning:
            # Some local models (a GGUF whose chat template never closes its <think>) put the whole reply into
            # the reasoning field and leave the answer empty: the turn ended with nothing written. Their last
            # reasoning is the reply (a short one whole, a long one — its last paragraph); shown and kept as the answer.
            thought = ''.join(self.reasoning).strip()
            paragraphs = [part.strip() for part in re.split(r'\n\s*\n', thought) if part.strip()]
            text = thought if len(thought) <= 600 or not paragraphs else paragraphs[-1]
            if text and self.on_text is not None:
                self.on_text(text)
        try:
            from .model_speed import record
            record(self.usage, self.timings, self.first, time.monotonic())
        except Exception:  # noqa: BLE001 - a speed note never breaks an answer
            pass
        return Completion(text, tuple(calls), self.usage, ''.join(self.reasoning)[-60000:] if calls else '')


class ChatCompletionsProvider:
    def __init__(self, profile, cancel_event=None, semaphore=None, *, office_generation=None, catalog_generation=None):
        self.profile = profile
        if office_generation is not None and (not isinstance(office_generation,str) or len(office_generation)!=64 or any(c not in '0123456789abcdef' for c in office_generation)):
            raise ProviderError('Invalid Office generation')
        if catalog_generation is not None and (office_generation is None or not isinstance(catalog_generation,str) or len(catalog_generation)!=64 or any(c not in '0123456789abcdef' for c in catalog_generation)):
            raise ProviderError('Invalid catalog generation')
        self.catalog_generation=catalog_generation
        self.office_generation=office_generation
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self.semaphore = semaphore if semaphore is not None else threading.BoundedSemaphore(profile.slots)

    def _check_cancelled(self):
        if self.cancel_event.is_set():
            raise ProviderError('Provider request cancelled')

    def _prepare_request(self, messages, tools, everyday=False):
        self._check_cancelled()
        try:
            profile = ModelProfile(**vars(self.profile))
            endpoint = profile.base_url.rstrip('/') + '/chat/completions'
            endpoint.encode('ascii')
        except (TypeError, ValueError, UnicodeError):
            raise ProviderError('Provider profile or endpoint is invalid') from None
        for generation in (self.office_generation, self.catalog_generation):
            if generation is not None and (type(generation) is not str or len(generation) != 64 or any(c not in '0123456789abcdef' for c in generation)):
                raise ProviderError('Invalid provider generation')
        if self.catalog_generation is not None and self.office_generation is None:
            raise ProviderError('Invalid provider generation')
        headers = {'Content-Type': 'application/json', 'Accept': 'text/event-stream'}
        if self.office_generation is not None:headers['X-Unicore-Office-Generation']=self.office_generation
        if self.catalog_generation is not None:headers['X-Unicore-Catalog-Generation']=self.catalog_generation
        if profile.api_key_env:
            key = os.environ.get(profile.api_key_env)
            if not key:
                raise ProviderError('Missing API key environment variable: ' + profile.api_key_env)
            if any(ord(c) < 32 or ord(c) == 127 for c in key):
                raise ProviderError('API key environment variable contains invalid characters')
            try:
                key.encode('latin-1')
            except UnicodeError:
                raise ProviderError('API key environment variable contains invalid characters') from None
            headers['Authorization'] = 'Bearer ' + key
        # OpenAI's own API takes max_completion_tokens (its newer models refuse max_tokens); others keep max_tokens.
        limit = 'max_completion_tokens' if urlsplit(profile.base_url).hostname == 'api.openai.com' else 'max_tokens'
        # /settings (runtime_settings): the main conversation and its executors follow the person's limit; side
        # requests that set their own budget (btw, summaries) keep it.
        output = profile.max_output
        timeout = profile.timeout
        rage = getattr(self, 'follow_settings', False) and not everyday
        if getattr(self, 'follow_settings', False) and not everyday:
            from .runtime_settings import output_limit, request_timeout
            output, timeout = output_limit(output, profile.base_url), request_timeout(timeout)
        elif getattr(self, 'follow_settings', False):
            from .runtime_settings import request_timeout
            timeout = request_timeout(timeout)
        payload = {'model': profile.model, 'messages': single_system(messages),
                   limit: output, 'stream': True}
        if profile.stream_usage:
            payload['stream_options'] = {'include_usage': True}
        try:                    # /think (think.py): the conversation's level; side requests the lightest one
            from .think import kwargs as _think
            chosen = _think(profile.base_url, side=not getattr(self, 'follow_settings', False))
        except Exception:  # noqa: BLE001 - a setting, never a reason for a request to fail
            chosen = None
        if chosen and not everyday:
            payload['chat_template_kwargs'] = chosen
        if tools:
            payload['tools'] = tools
            if getattr(self, 'tool_choice', None) == 'none':
                payload['tool_choice'] = 'none'      # the tools stay listed (the cached prefix), none is called
        self._temperature_sent = False
        forced = getattr(self, 'forced_sampling', None)
        if forced and not everyday:                             # /autotemp: one temperature on trial
            payload.update(forced)
            self._temperature_sent = True
        elif getattr(self, 'follow_settings', False) and not everyday:
            from . import temperature as _temperature           # /temperature: a number, or «auto» — by the situation
            chosen = _temperature.sampling(messages, profile)
            if chosen:
                payload.update(chosen)
                self._temperature_sent = True
        self._rage_extra = False
        self._limit_raised = output > int(profile.max_output or 0)
        try:
            data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            # 6.12 (OpenCode): what the window leaves after this request (≈3 bytes a token, 15 % to spare), not more
            window = int(getattr(profile, 'context_window', 0) or 0)
            if window > 0:
                room = int(window * 0.99 - len(data) / 3 * 1.15)
                fitted = max(1024, min(output, room))
                if fitted != output:
                    output = payload[limit] = fitted
                    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if rage:
                # /rage (rage.py): the longest answer the window leaves room for, a longer wait, high reasoning effort
                from . import rage as _rage
                bigger, extra = _rage.output_for(profile, output, len(data)), _rage.reasoning(profile)
                if bigger != output or extra:
                    payload[limit] = bigger
                    payload.update(extra)
                    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
                    self._rage_extra = True
                timeout = _rage.timeout_for(timeout)
        except (ValueError, TypeError, RecursionError, UnicodeError):
            raise ProviderError('Request messages or tools are not valid JSON') from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise ProviderError('Provider request exceeded the size limit')
        return _PreparedRequest(endpoint, tuple(headers.items()), data, timeout, is_loopback(urlsplit(profile.base_url).hostname))

    def complete(self, messages, tools, on_text=None):
        prepared = self._prepare_request(messages, tools)
        extra = getattr(self, '_rage_extra', False)
        sent = getattr(self, '_temperature_sent', False)
        raised = getattr(self, '_limit_raised', False)
        try:
            return self._complete_prepared(prepared, on_text)
        except ProviderError as exc:
            # /rage asked for more than this server takes, a limit above the profile's was refused, or the model does
            # not take a temperature (HTTP 400: refused before generating anything, so sending again repeats nothing):
            # once more with the profile's limit and without the extra fields; a model that refused the temperature
            # is not sent one again — only when the error names it (6.12: an overflow 400 is not about temperature).
            if not (extra or sent or raised) or getattr(exc, 'status', None) != 400 or self.cancel_event.is_set():
                raise
            if sent and re.search(r'temperat|top_p|top_k|min_p|sampling|penalt', str(exc), re.I):
                from . import temperature as _temperature
                _temperature.refused(self.profile)
        return self._complete_prepared(self._prepare_request(messages, tools, everyday=True), on_text)

    def _complete_prepared(self, prepared, on_text=None, *, _strict=False):
        cancel_event = self.cancel_event
        streamed = [False]

        def guarded(chunk):
            streamed[0] = True
            if on_text is not None:
                on_text(chunk)
        guarded.on_thought = getattr(on_text, 'on_thought', None)
        attempt = 0
        failed_at = None
        while True:
            try:
                return self._complete_attempt(prepared, guarded, _strict)
            except ProviderError as exc:
                failed_at = time.monotonic() if failed_at is None else failed_at
                delay = retry_delay(exc, attempt, streamed[0], time.monotonic() - failed_at)
                if delay is None or cancel_event.is_set():
                    exc.attempts = attempt + 1
                    if attempt:
                        exc.args = (str(exc) + ' · попыток: ' + str(attempt + 1),)
                    raise
                attempt += 1
                listener = RETRY_LISTENER
                if callable(listener):
                    try:
                        what = ('лимит запросов' if exc.status == 429 else
                                'сервер перегружен' if exc.status is not None else 'нет соединения')
                        wait = '%d с' % round(delay) if delay < 90 else '%d мин' % round(delay / 60)
                        listener('Модель: %s — повтор %d через %s · /settings — как повторять' % (what, attempt, wait))
                    except Exception:  # noqa: BLE001 - a notice must never break the request
                        pass
                if cancel_event.wait(delay):
                    raise ProviderError('Provider request cancelled') from None

    def _complete_attempt(self, prepared, on_text, _strict):
        cancel_event = self.cancel_event
        semaphore = self.semaphore
        def check_cancelled():
            if cancel_event.is_set():
                raise ProviderError('Provider request cancelled')
        check_cancelled()
        request = Request(prepared.endpoint, data=prepared.data, headers=dict(prepared.headers), method='POST')
        transport = _RequestTransport(cancel_event)
        handlers = [_RejectRedirects(), _OwnedHTTPHandler(transport), _OwnedHTTPSHandler(transport)]
        if prepared.loopback:
            handlers.append(ProxyHandler({}))
        opener = build_opener(*handlers)
        acquired = False
        deadline = time.monotonic() + prepared.timeout
        try:
            while not acquired:
                check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProviderError('Timed out waiting for an endpoint slot')
                acquired = semaphore.acquire(timeout=min(.1, remaining))
            check_cancelled()
            transport.start()
            with opener.open(request, timeout=prepared.timeout) as response:
                if response.status != 200:
                    raise ProviderError('Endpoint returned HTTP status ' + str(response.status))
                if response.headers.get_content_type() != 'text/event-stream':
                    raise ProviderError('Endpoint did not return a streaming SSE response')
                if _strict and not _trusted_builtin(self):
                    raise ProviderError('Provider changed during request dispatch')
                reader = self._read_stream
                if _trusted_builtin(self) and getattr(reader, '__func__', None) is _PINNED_METHODS['_read_stream']:
                    result = reader(response, on_text, _timeout=prepared.timeout, _cancel_event=cancel_event)
                else:
                    result = reader(response, on_text)
        except HTTPError as error:
            try:
                detail = _error_detail(error)
            finally:
                error.close()
            check_cancelled()
            message = 'Endpoint returned HTTP status ' + str(error.code)
            if error.code in _STATUS_HINTS:
                message += ': ' + _STATUS_HINTS[error.code]
            for name, value in prepared.headers:
                if name == 'Authorization' and len(value) > 12:
                    detail = detail.replace(value[7:], '[KEY]')
            if detail:
                message += ' · ' + detail
            raise ProviderError(message, refused=error.code in REFUSED_STATUSES, status=error.code,
                                retry_after=_retry_after(error)) from None
        except (URLError, OSError, HTTPException, UnicodeError, ValueError):
            check_cancelled()
            raise ProviderError('Provider connection failed or timed out', connection=True) from None
        finally:
            try:
                if transport.thread.ident is not None:
                    try:
                        transport.stop()
                    except OSError:
                        raise ProviderError('Provider transport cleanup failed') from None
            finally:
                if acquired:
                    semaphore.release()
        check_cancelled()
        return result

    def _check_stream_active(self, deadline):
        self._check_cancelled()
        if time.monotonic() >= deadline:
            raise ProviderError('Provider stream timed out')

    def _read_stream(self, response, on_text, *, _timeout=None, _cancel_event=None):
        assembly = _Assembly(on_text)
        consumed = 0
        pending = []
        line_buffer = bytearray()
        search_from = 0
        # The profile timeout is how long the model may stay SILENT, not how long the whole answer may take: a slow
        # A generous hard cap still ends a stream that only trickles.
        idle = self.profile.timeout if _timeout is None else _timeout
        started = time.monotonic()
        hard_stop = started + max(idle * 15, 1800.0)
        deadline = started + idle
        def check_active():
            if _cancel_event is None:
                self._check_stream_active(deadline)
            else:
                if _cancel_event.is_set():
                    raise ProviderError('Provider request cancelled')
                if time.monotonic() >= deadline:
                    raise ProviderError('Provider stream timed out')
        # HTTPResponse.read1 returns available bytes from at most one raw read;
        # readline can wait indefinitely for a trickled SSE line. The fallback
        # reads one byte, never a requested block that must be filled first.
        read_available = getattr(response, 'read1', None)
        while True:
            check_active()
            raw = read_available(65536) if callable(read_available) else response.read(1)
            # Check even after EOF or a final [DONE] delimiter arrives late.
            check_active()
            consumed += len(raw)
            if raw:
                deadline = min(hard_stop, time.monotonic() + idle)      # the model is still writing
            if consumed > MAX_RESPONSE_BYTES:
                raise ProviderError('Provider stream exceeded the size limit')
            if not raw:
                raise ProviderError('Provider stream ended before [DONE]')
            line_buffer.extend(raw)
            while True:
                check_active()
                line_end = line_buffer.find(b'\n', search_from)
                if line_end < 0:
                    if len(line_buffer) > MAX_LINE_BYTES:
                        raise ProviderError('Provider stream exceeded the size limit')
                    search_from = len(line_buffer)
                    break
                if line_end + 1 > MAX_LINE_BYTES:
                    raise ProviderError('Provider stream exceeded the size limit')
                raw_line = bytes(line_buffer[:line_end + 1])
                del line_buffer[:line_end + 1]
                search_from = 0
                try:
                    line = raw_line.decode('utf-8').rstrip('\r\n')
                except UnicodeError:
                    raise ProviderError('Provider stream is not valid UTF-8') from None
                if not line:
                    if not pending:
                        continue
                    value = '\n'.join(pending)
                    pending = []
                    if value == '[DONE]':
                        result = assembly.completion()
                        check_active()
                        return result
                    assembly.accept(_json(value))
                elif line.startswith('data:'):
                    value = line[5:]
                    pending.append(value[1:] if value.startswith(' ') else value)
                elif line == 'data':
                    pending.append('')
                # SSE comments and other fields are metadata, never actions.


@dataclass(frozen=True, repr=False)
class _PreparedRequest:
    endpoint: str
    headers: tuple
    data: bytes
    timeout: float
    loopback: bool


class _PreparedToken:
    # Deliberately no request/secret fields or useful repr. Only issued registry
    # entries authorize the builtin early-preparation path.
    __slots__ = ('__weakref__',)


_PREPARED = weakref.WeakKeyDictionary()
_PREPARED_LOCK = threading.Lock()
_PINNED_METHODS = {name: getattr(ChatCompletionsProvider, name) for name in (
    'complete', '_prepare_request', '_complete_prepared', '_complete_attempt', '_check_cancelled',
    '_read_stream', '_check_stream_active')}
_BUILTIN_TYPE = ChatCompletionsProvider


def _trusted_builtin(provider):
    return (type(provider) is _BUILTIN_TYPE and
            all(getattr(_BUILTIN_TYPE, name, None) is fn and
                getattr(getattr(provider, name, None), '__func__', None) is fn
                for name, fn in _PINNED_METHODS.items()))


def _request_binding(provider):
    profile = provider.profile
    if type(profile) is not ModelProfile:
        raise ProviderError('Provider profile is invalid')
    # Snapshot values, not the supposedly frozen object's identity: malicious
    # object.__setattr__ must not mutate the recorded comparison as well.
    values = tuple(getattr(profile, name) for name in ModelProfile.__dataclass_fields__)
    return (values, provider.office_generation, provider.catalog_generation,
            provider.cancel_event, provider.semaphore)


def prepare_builtin_request(provider, messages, tools):
    """Local preparation only, for the exact unmodified builtin. No transport.

    None retains the old conservative dispatch boundary for custom/wrapped
    providers. Request secrets are transient and never returned for persistence.
    """
    if not _trusted_builtin(provider):
        return None
    binding = _request_binding(provider)
    prepared = _PINNED_METHODS['_prepare_request'](provider, messages, tools)
    if not _trusted_builtin(provider) or _request_binding(provider) != binding:
        raise ProviderError('Provider changed during request preparation')
    token = _PreparedToken()
    with _PREPARED_LOCK:
        _PREPARED[token] = (provider, binding, prepared)
    return token


def single_system(messages):
    """One system message, at the start — what strict chat templates demand (Qwen, Llama, Mistral in llama.cpp,
    LM Studio, Ollama: «System message must be at the beginning» → HTTP 500, 24.11). The system messages that open
    the conversation (the prompt, the mode, plan or YOLO+ note) become one; a later one (a note in the middle of
    the history) goes as the person's side of the dialogue, labelled, joined to a neighbouring user message so
    roles still alternate. The stored history is not changed: only this request."""
    if not isinstance(messages, list):
        return messages
    out = []
    leading = True
    for message in messages:
        if not isinstance(message, dict):
            out.append(message)
            continue
        role = message.get('role')
        content = message.get('content')
        if role == 'system' and leading:
            if out and out[-1].get('role') == 'system' and isinstance(out[-1].get('content'), str) and isinstance(content, str):
                out[-1] = dict(out[-1], content=out[-1]['content'] + '\n\n' + content)
            else:
                out.append(message)
            continue
        leading = False
        if role == 'system':
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            text = '[Unicore, служебная заметка] ' + text
            if out and out[-1].get('role') == 'user' and isinstance(out[-1].get('content'), str):
                out[-1] = dict(out[-1], content=out[-1]['content'] + '\n\n' + text)
            else:
                out.append({'role': 'user', 'content': text})
            continue
        if role == 'user' and out and isinstance(out[-1], dict) and out[-1].get('role') == 'user' \
                and isinstance(out[-1].get('content'), str) and isinstance(content, str) \
                and out[-1]['content'].startswith('[Unicore, служебная заметка]'):
            out[-1] = dict(message, content=out[-1]['content'] + '\n\n' + content)
            continue
        out.append(message)
    return out


def complete_builtin_request(provider, token, on_text=None):
    """Consume an issued request once; every failure here is after journal start.

    Captured auth/body are used even if environment or input objects changed.
    Structural provider drift instead refuses, without downgrading uncertainty.
    """
    if type(token) is not _PreparedToken:
        raise ProviderError('Invalid prepared provider request')
    with _PREPARED_LOCK:
        entry = _PREPARED.pop(token, None)
    if entry is None or entry[0] is not provider:
        raise ProviderError('Invalid or consumed prepared provider request')
    _, binding, prepared = entry
    current = _request_binding(provider)
    if (not _trusted_builtin(provider) or current[:3] != binding[:3] or
            current[3] is not binding[3] or current[4] is not binding[4]):
        raise ProviderError('Provider changed after request preparation')
    def checked_text(chunk):
        if on_text is not None:
            on_text(chunk)
        after = _request_binding(provider)
        if (not _trusted_builtin(provider) or after[:3] != binding[:3] or
                after[3] is not binding[3] or after[4] is not binding[4]):
            raise ProviderError('Provider changed during request dispatch')
    checked_text.on_thought = getattr(on_text, 'on_thought', None)
    result = _PINNED_METHODS['_complete_prepared'](provider, prepared, checked_text, _strict=True)
    after = _request_binding(provider)
    if (not _trusted_builtin(provider) or after[:3] != binding[:3] or
            after[3] is not binding[3] or after[4] is not binding[4]):
        raise ProviderError('Provider changed during request dispatch')
    return result


def discard_builtin_request(token):
    """Forget only a genuine transient token; no transport or user callbacks."""
    if type(token) is _PreparedToken:
        with _PREPARED_LOCK:
            _PREPARED.pop(token, None)


def prepare_builtin_bound_request(provider, messages, tools, *, key_name, key_value):
    """Restrict genuine captured auth to a private guard snapshot, never override it."""
    token = prepare_builtin_request(provider, messages, tools)
    if token is None:
        raise ProviderError('Guarded request requires an unchanged builtin provider')
    try:
        with _PREPARED_LOCK:
            entry = _PREPARED.get(token)
        if entry is None or entry[0] is not provider:
            raise ProviderError('Invalid prepared provider request')
        _, binding, prepared = entry
        fields = tuple(ModelProfile.__dataclass_fields__)
        captured_name = binding[0][fields.index('api_key_env')]
        headers = dict(prepared.headers)
        if type(key_name) is not str or captured_name != key_name:
            raise ProviderError('Guarded request credentials changed')
        if key_name:
            if type(key_value) is not str or not key_value or headers.get('Authorization') != 'Bearer ' + key_value:
                raise ProviderError('Guarded request credentials changed')
        elif key_value is not None or 'Authorization' in headers:
            raise ProviderError('Guarded request credentials changed')
        return token
    except BaseException:
        discard_builtin_request(token)
        raise


def prepare_trusted_request(provider, messages, tools):
    """Exact builtin or factory-issued guarded preparation; never generic unwrap."""
    token = prepare_builtin_request(provider, messages, tools)
    if token is not None:
        return token
    from .guarded_preflight import prepare_guarded_request
    return prepare_guarded_request(provider, messages, tools)


def complete_trusted_request(provider, token, on_text=None):
    if type(token) is _PreparedToken:
        return complete_builtin_request(provider, token, on_text)
    from .guarded_preflight import complete_guarded_request
    return complete_guarded_request(provider, token, on_text)


def discard_trusted_request(token):
    if token is None:
        return
    if type(token) is _PreparedToken:
        discard_builtin_request(token)
        return
    from .guarded_preflight import discard_guarded_request
    discard_guarded_request(token)
