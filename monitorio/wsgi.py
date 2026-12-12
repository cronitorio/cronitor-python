"""WSGI middleware: each request gets its own scope, and an exception that escapes the
application, including while the response body is iterated, is sent as unhandled."""
from . import capture, scope, web


class MonitorioWSGIMiddleware(object):
    def __init__(self, app, mechanism='wsgi'):
        self.app = app
        self.mechanism = mechanism
        self.raw = mechanism == 'wsgi'

    def __call__(self, environ, start_response):
        request_scope = scope.fresh()
        (request_scope.fallbacks if self.raw else request_scope.processors).append(
            lambda event: _add_request(event, environ, self.raw))
        with scope.use(request_scope):
            try:
                result = self.app(environ, start_response)
            except Exception as e:
                capture._capture_exception(e, mechanism=self.mechanism, handled=False)
                raise
        if isinstance(result, (list, tuple, bytes)) or _is_file_wrapper(result, environ):
            return result
        return _ScopedResponse(result, request_scope, self.mechanism)


def _is_file_wrapper(result, environ):
    wrapper = environ.get('wsgi.file_wrapper')
    return isinstance(wrapper, type) and isinstance(result, wrapper)


class _ScopedResponse(object):
    def __init__(self, result, request_scope, mechanism):
        self._result = result
        self._scope = request_scope
        self._mechanism = mechanism

    def __iter__(self):
        with scope.use(self._scope):
            iterator = self._step(iter, self._result)
        while True:
            with scope.use(self._scope):
                try:
                    chunk = self._step(next, iterator)
                except StopIteration:
                    return
            yield chunk

    def close(self):
        close = getattr(self._result, 'close', None)
        if close is not None:
            with scope.use(self._scope):
                self._step(close)

    def _step(self, func, *args):
        try:
            return func(*args)
        except StopIteration:
            raise
        except Exception as e:
            capture._capture_exception(e, mechanism=self._mechanism, handled=False)
            raise


CronitorWSGIMiddleware = MonitorioWSGIMiddleware

capture.hide_frames(MonitorioWSGIMiddleware.__call__, _ScopedResponse._step)


def request_url(environ):
    host = environ.get('HTTP_HOST')
    if not host:
        host = environ.get('SERVER_NAME', '')
        port = environ.get('SERVER_PORT')
        scheme = environ.get('wsgi.url_scheme', 'http')
        if port and (scheme, port) not in (('http', '80'), ('https', '443')):
            host = '%s:%s' % (host, port)
    return '%s://%s%s' % (environ.get('wsgi.url_scheme', 'http'), host, request_path(environ, ''))


def request_path(environ, default='/'):
    return environ.get('SCRIPT_NAME', '') + web.path_only(environ.get('PATH_INFO', default))


def _header_pairs(environ):
    for key, value in environ.items():
        if key.startswith('HTTP_'):
            yield key[5:].replace('_', '-').title(), value
        elif key in ('CONTENT_TYPE', 'CONTENT_LENGTH') and value:
            yield key.replace('_', '-').title(), value


def _add_request(event, environ, raw=True):
    try:
        if raw:
            event.setdefault('transaction', web.normalized_path(request_path(environ)))
        event.setdefault('request', web.request(
            request_url(environ), environ.get('REQUEST_METHOD'), environ.get('QUERY_STRING', ''),
            _header_pairs(environ), None if raw else environ.get('HTTP_COOKIE'), environ.get('REMOTE_ADDR'),
            {key: environ[key] for key in ('SERVER_NAME', 'SERVER_PORT') if key in environ}))
        web.set_user(event, None, environ.get('HTTP_X_FORWARDED_FOR'), environ.get('REMOTE_ADDR'))
    except Exception:
        pass
