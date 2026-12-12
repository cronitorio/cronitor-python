"""ASGI middleware: each HTTP or websocket connection gets its own scope, and an
exception that escapes the application is sent as unhandled. The JSON or form body the
application read is sent only with ``monitorio.send_default_pii``."""
import json
from urllib.parse import parse_qsl

import monitorio
from . import capture, scope, web

MAX_BODY_BYTES = 10 * 1024
_PARSED_TYPES = ('application/json', 'application/x-www-form-urlencoded')


class MonitorioASGIMiddleware(object):
    def __init__(self, app, mechanism='asgi', transaction=None):
        self.app = app
        self.mechanism = mechanism
        self.transaction = transaction
        self.raw = mechanism == 'asgi'

    async def __call__(self, asgi_scope, receive, send):
        if asgi_scope.get('type') not in ('http', 'websocket'):
            return await self.app(asgi_scope, receive, send)
        # without send_default_pii the body is never sent, so no copy of it is kept either
        body = _BodyRecorder(receive, asgi_scope) if monitorio.send_default_pii else None
        root_path = asgi_scope.get('root_path', '')
        with scope.isolated() as request_scope:
            (request_scope.fallbacks if self.raw else request_scope.processors).append(
                lambda event: add_request(event, asgi_scope, self.transaction, body, root_path, self.raw))
            try:
                return await self.app(asgi_scope, receive if body is None else body.receive, send)
            except Exception as e:
                capture._capture_exception(e, mechanism=self.mechanism, handled=False)
                raise


class _BodyRecorder(object):
    """Keeps a copy of the first ``MAX_BODY_BYTES`` of a JSON or form body as the app reads it."""

    def __init__(self, receive, asgi_scope):
        self._receive = receive
        self._chunks = []
        self._size = 0
        content_type = dict(_headers(asgi_scope)).get('content-type', '')
        self._content_type = next((kind for kind in _PARSED_TYPES if content_type.startswith(kind)), None)

    async def receive(self):
        message = await self._receive()
        if self._content_type and message.get('type') == 'http.request' and self._size <= MAX_BODY_BYTES:
            chunk = message.get('body') or b''
            self._chunks.append(chunk)
            self._size += len(chunk)
        return message

    def data(self):
        if not self._chunks or self._size > MAX_BODY_BYTES:
            return None
        raw = b''.join(self._chunks).decode('utf-8', 'replace')
        try:
            parsed = json.loads(raw) if self._content_type == 'application/json' else dict(parse_qsl(raw))
        except ValueError:
            return None
        return web.scrubbed(parsed)


CronitorASGIMiddleware = MonitorioASGIMiddleware

capture.hide_frames(MonitorioASGIMiddleware.__call__)


def _headers(asgi_scope):
    for name, value in asgi_scope.get('headers') or ():
        yield name.decode('latin-1').lower(), value.decode('latin-1')


def request_path(asgi_scope):
    root_path, path = asgi_scope.get('root_path', ''), web.path_only(asgi_scope.get('path', ''))
    return path if path.startswith(root_path) else root_path + path


def request_url(asgi_scope, headers):
    scheme = asgi_scope.get('scheme') or ('ws' if asgi_scope.get('type') == 'websocket' else 'http')
    host = headers.get('host')
    if not host:
        server = asgi_scope.get('server') or ('', None)
        host = server[0] if server[1] in (None, 80, 443) else '%s:%s' % server
    return '%s://%s%s' % (scheme, host, request_path(asgi_scope))


def add_request(event, asgi_scope, transaction=None, body=None, root_path='', raw=True):
    try:
        headers = dict(_headers(asgi_scope))
        name = transaction(asgi_scope, root_path) if transaction else None
        if raw:
            name = web.normalized_path(request_path(asgi_scope))
        if name:
            event.setdefault('transaction', name)
        client = asgi_scope.get('client') or (None, None)
        query = asgi_scope.get('query_string') or b''
        event.setdefault('request', web.request(
            request_url(asgi_scope, headers), asgi_scope.get('method', 'GET' if asgi_scope.get('type') == 'http' else None),
            query.decode('latin-1') if isinstance(query, bytes) else query, headers.items(),
            None if raw else headers.get('cookie'), client[0]))
        data = body.data() if body is not None and monitorio.send_default_pii else None
        if data is not None and isinstance(event.get('request'), dict):
            event['request']['data'] = data
        user = asgi_scope.get('user')
        identity = {}
        if user is not None and getattr(user, 'is_authenticated', False):
            identity = {'username': str(getattr(user, 'display_name', '') or getattr(user, 'username', ''))}
            identity = {k: v for k, v in identity.items() if v}
        if not raw:
            web.set_user(event, identity, headers.get('x-forwarded-for'), client[0])
    except Exception:
        pass
