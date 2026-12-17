"""Usage, speed and failures of an MCP server, measured where its HTTP requests come in.

    app = monitorio.mcp.ASGIMiddleware(app, server='acme', account=lambda scope: scope['state']['account_id'])

    @monitorio.mcp.django_view(server='acme', account=lambda request: request.user.pk)
    def mcp(request): ...

Both read the JSON-RPC message around the handler, so they work with any MCP library or none, and see
requests that never reach one, such as a rejected sign-in. Tool arguments and results are never sent,
only their sizes. A tool call is sent as one entry. Everything else (tool lists, handshakes, rejected
requests) is counted, and the counts are sent with the calls.
"""
import asyncio
import functools
import json
import logging
import os
import threading
import time
import uuid

import monitorio
from . import capture, ingest

logger = logging.getLogger(__name__)

TOOL_CALL = 'tools/call'
REJECTED = (401, 403)
FLUSH_SECONDS = 10.0
MAX_CALLS = 100
# a body over this is measured, but not read for its method or its errors
MAX_BODY_BYTES = 1024 * 1024

CLIENT_INFO = 'io.modelcontextprotocol/clientInfo'
PROTOCOL_VERSION = 'io.modelcontextprotocol/protocolVersion'
# the _meta keys hosts are known to name the conversation by
CONVERSATION_KEYS = ('openai/session', 'vscode.conversationId', 'com.anthropic/session', 'gen_ai.conversation.id',
                     'sessionId')

COUNTED_BY = ('method', 'outcome', 'status', 'error_code', 'account', 'client', 'client_version', 'protocol')


class _Buffer(object):
    """Entries waiting to be sent: every tool call, and one counter for each kind of other request."""

    def __init__(self, server):
        self.server = server
        self._lock = threading.Lock()
        self._reset()

    def _reset(self):
        self._pid = os.getpid()
        self._calls = []
        self._counted = {}
        self._timer = None

    def add(self, entry):
        if self._pid != os.getpid():
            # a forked child: the entries are the parent's to send, and its lock may be held forever
            self._lock = threading.Lock()
            self._reset()
        with self._lock:
            if entry['method'] == TOOL_CALL and entry['status'] not in REJECTED:
                self._calls.append(entry)
            else:
                self._count(entry)
            full = len(self._calls) + len(self._counted) >= MAX_CALLS
            if self._timer is None and not full:
                self._timer = threading.Timer(FLUSH_SECONDS, self.flush)
                self._timer.daemon = True
                self._timer.start()
        if full:
            self.flush()

    def _count(self, entry):
        entry.update(duration_ms=0, tool=None, conversation=None)
        counted = self._counted.setdefault(tuple(entry[name] for name in COUNTED_BY), entry)
        if counted is not entry:
            for name in ('count', 'request_bytes', 'response_bytes'):
                counted[name] += entry[name]

    def flush(self):
        if self._pid != os.getpid():
            return
        with self._lock:
            entries = self._calls + list(self._counted.values())
            if self._timer is not None:
                self._timer.cancel()
            self._reset()
        if entries:
            ingest.submit_item('mcp_calls', {
                'server': self.server,
                'environment': monitorio.environment,
                'release': monitorio.release,
                'calls': entries,
            })


_buffers = {}


def _buffer(server):
    return _buffers.setdefault(server, _Buffer(server))


def _flush_buffers():
    for buffer in list(_buffers.values()):
        buffer.flush()


ingest.before_flush(_flush_buffers)


def record(server, http_method, headers, request_body, status, response_body, duration, account=None,
           request_bytes=None, response_bytes=None, cancelled=False):
    """Add one HTTP request to an MCP server. Never raises.

    ``headers`` is a dict with lower-case names. Pass None for a body that was not kept, and its size.
    ``duration`` is in seconds.
    """
    try:
        # 202 answers a notification
        if not ingest.configured() or status == 202 or (http_method != 'POST' and status < 400):
            return
        messages = _messages(request_body) if http_method == 'POST' else []
        answers = _answers(response_body) if any(m.get('method') == TOOL_CALL for m in messages) else {}
        sizes = (len(request_body or b'') if request_bytes is None else request_bytes,
                 len(response_body or b'') if response_bytes is None else response_bytes)
        shared = {
            'timestamp': time.time() - duration,
            'status': status,
            'account': None if account is None else str(account),
            'duration_ms': round(duration * 1000, 3),
            'count': 1,
        }
        for message in messages or [{'method': _unread_method(http_method, headers)}]:
            entry = dict(shared, id=uuid.uuid4().hex, request_bytes=sizes[0] // max(1, len(messages)),
                         response_bytes=sizes[1] // max(1, len(messages)))
            entry.update(_describe(message, headers))
            answer = answers.get(_answer_key(message.get('id')), {})
            entry['outcome'], entry['error_code'] = _outcome(status, answer, cancelled)
            if _is_task(message, answer):
                # the answer only says that the tool started
                entry['duration_ms'] = 0
            _buffer(server).add(entry)
        ingest.register_atexit()
    except Exception as e:
        logger.warning('Monitor.io could not record an MCP request: %s', type(e).__name__)


def _unread_method(http_method, headers):
    return headers.get('mcp-method', '') if http_method == 'POST' else http_method


def _messages(body):
    """The requests in a JSON-RPC body, without notifications and answers."""
    try:
        parsed = json.loads(body or b'')
    except ValueError:
        return []
    messages = parsed if isinstance(parsed, list) else [parsed]
    return [m for m in messages if isinstance(m, dict) and isinstance(m.get('method'), str) and 'id' in m]


def _answer_key(request_id):
    return (type(request_id).__name__, request_id) if isinstance(request_id, (str, int)) else None


def _answers(body):
    """The answers that report an error or a task, by request id. Others are not worth parsing."""
    if not body or not any(marker in body for marker in (b'"isError"', b'"error"', b'"task"')):
        return {}
    texts = [body]
    if not body.lstrip()[:1] in (b'{', b'['):
        texts = [line[5:] for line in body.splitlines() if line.startswith(b'data:')]      # server-sent events
    answers = {}
    for text in texts:
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        for answer in parsed if isinstance(parsed, list) else [parsed]:
            if isinstance(answer, dict) and ('result' in answer or 'error' in answer):
                answers[_answer_key(answer.get('id'))] = answer
    return answers


def _outcome(status, answer, cancelled):
    """``(outcome, JSON-RPC error code)``. Most failures of a tool are sent with HTTP 200."""
    error, result = answer.get('error'), answer.get('result')
    if cancelled:
        return 'cancelled', 0
    if isinstance(error, dict):
        code = error.get('code')
        return 'rpc_error', code if isinstance(code, int) else 0
    if status >= 400:
        return 'http_error', 0
    if isinstance(result, dict) and result.get('isError'):
        return 'tool_error', 0
    return 'ok', 0


def _is_task(message, answer):
    result = answer.get('result')
    return _dict(message.get('params')).get('task') is not None or (
        isinstance(result, dict) and (result.get('resultType') == 'task' or isinstance(result.get('task'), dict)))


def _dict(value):
    return value if isinstance(value, dict) else {}


def _describe(message, headers):
    method, params = message['method'], _dict(message.get('params'))
    meta = _dict(params.get('_meta'))
    client = _dict(meta.get(CLIENT_INFO) or (params.get('clientInfo') if method == 'initialize' else None))
    name, version = client.get('name'), client.get('version')
    if not name:
        # older clients only give their name in the handshake, so other requests are told apart by User-Agent
        product = headers.get('user-agent', '').split(' ', 1)[0]
        name, _, version = product.partition('/')
    tool = params.get('name') or headers.get('mcp-name') if method == TOOL_CALL else None
    return {
        'method': method,
        'tool': tool,
        'client': name,
        'client_version': version,
        'protocol': (meta.get(PROTOCOL_VERSION) or headers.get('mcp-protocol-version')
                     or (params.get('protocolVersion') if method == 'initialize' else None)),
        'conversation': next((meta[key] for key in CONVERSATION_KEYS if isinstance(meta.get(key), str)), None),
    }


def _account(account, request):
    """The owner's id for the caller. A request that was rejected before sign-in often has none."""
    if account is None:
        return None
    try:
        return account(request)
    except Exception:
        return None


def django_view(server, account=None):
    """Decorator for the Django view that serves MCP.

    ``account`` takes the request after the view has run, and returns your id for the account that called.
    """
    def decorate(view):
        @functools.wraps(view)
        def wrapped(request, *args, **kwargs):
            started, status, response = time.monotonic(), 500, None
            try:
                response = view(request, *args, **kwargs)
                status = response.status_code
                return response
            finally:
                _record_django(server, account, request, response, status, time.monotonic() - started)
        return wrapped
    return decorate


def _record_django(server, account, request, response, status, duration):
    try:
        # a view that rejects a request may not have read its body, and it cannot be read after a stream was
        body = request.body
    except Exception:
        body = b''
    content = b'' if response is None or getattr(response, 'streaming', False) else response.content
    record(server, request.method, {name.lower(): value for name, value in request.headers.items()},
           body if len(body) <= MAX_BODY_BYTES else None, status,
           content if len(content) <= MAX_BODY_BYTES else None, duration, _account(account, request),
           request_bytes=len(body), response_bytes=len(content))


class _Body(object):
    """Counts a body's bytes and keeps them while they are few enough to read."""

    def __init__(self):
        self.size = 0
        self._chunks = []

    def add(self, chunk):
        self.size += len(chunk)
        if self._chunks is not None:
            self._chunks.append(chunk)
            if self.size > MAX_BODY_BYTES:
                self._chunks = None

    def value(self):
        return None if self._chunks is None else b''.join(self._chunks)


class ASGIMiddleware(object):
    """Wraps an ASGI app that serves MCP at ``path``.

    ``account`` takes the ASGI scope after the app has run, and returns your id for the account that called.
    """

    def __init__(self, app, server, account=None, path='/mcp'):
        self.app = app
        self.server = server
        self.account = account
        self.path = path.rstrip('/')

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['path'].rstrip('/') != self.path:
            await self.app(scope, receive, send)
            return
        request, response = _Body(), _Body()
        state = {'status': 500, 'done': False, 'disconnected': False}

        async def measured_receive():
            message = await receive()
            if message['type'] == 'http.request':
                request.add(message.get('body', b''))
            elif message['type'] == 'http.disconnect' and not state['done']:
                state['disconnected'] = True
            return message

        async def measured_send(message):
            if message['type'] == 'http.response.start':
                state['status'] = message['status']
            elif message['type'] == 'http.response.body':
                response.add(message.get('body', b''))
                state['done'] = not message.get('more_body', False)
            await send(message)

        started = time.monotonic()
        try:
            await self.app(scope, measured_receive, measured_send)
        except asyncio.CancelledError:
            state['disconnected'] = not state['done']
            raise
        finally:
            headers = {name.decode('latin-1').lower(): value.decode('latin-1')
                       for name, value in scope.get('headers') or ()}
            record(self.server, scope['method'], headers, request.value(), state['status'], response.value(),
                   time.monotonic() - started, _account(self.account, scope), request_bytes=request.size,
                   response_bytes=response.size, cancelled=state['disconnected'] and not state['done'])


capture.hide_frames(ASGIMiddleware.__call__)
