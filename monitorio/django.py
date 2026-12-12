"""Django integration, installed by ``monitorio.init()`` when Django is importable.

Each request runs in its own scope. An exception that escapes a view is sent with the
request, the user (only with ``monitorio.send_default_pii``) and the URL route as the
transaction. The form fields a view has read are sent only with ``monitorio.send_default_pii``.
SQL queries become breadcrumbs: the statement without its parameters and without the literals in it.
"""
import re

import monitorio
from . import capture, integrations, scope, web

_ROUTE_PARAM = re.compile(r'<(?:[^>:]+:)?([^>]+)>')
_REGEX_GROUP = re.compile(r'\(\?P<(\w+)>[^)]*\)')
IGNORED_LOGGERS = ('django.server', 'django.security.DisallowedHost')


def install():
    from django.core.handlers.base import BaseHandler
    from django.core.signals import got_request_exception
    from django.db.backends.utils import CursorWrapper

    get_response = BaseHandler.get_response

    def patched_get_response(self, request):
        request_scope = scope.fresh()
        request_scope.processors.append(_processor(request))
        with scope.use(request_scope):
            response = get_response(self, request)
        _scope_stream(response, request_scope)
        return response
    BaseHandler.get_response = patched_get_response

    get_response_async = getattr(BaseHandler, 'get_response_async', None)
    if get_response_async is not None:
        async def patched_get_response_async(self, request):
            with scope.isolated() as request_scope:
                request_scope.processors.append(_processor(request))
                response = await get_response_async(self, request)
            _scope_stream(response, request_scope)
            return response
        BaseHandler.get_response_async = patched_get_response_async

    got_request_exception.connect(_on_request_exception, weak=False, dispatch_uid='monitorio')
    integrations.ignored_loggers.update(IGNORED_LOGGERS)

    execute, executemany = CursorWrapper.execute, CursorWrapper.executemany

    def patched_execute(self, sql, params=None):
        _query_breadcrumb(self, sql)
        return execute(self, sql, params)

    def patched_executemany(self, sql, param_list):
        _query_breadcrumb(self, sql)
        return executemany(self, sql, param_list)
    CursorWrapper.execute, CursorWrapper.executemany = patched_execute, patched_executemany


def _is_file(response):
    """True for a FileResponse the server can still send itself (wsgi.file_wrapper, sendfile).
    Assigning streaming_content would make Django stream the file through Python instead."""
    return getattr(response, 'file_to_stream', None) is not None


def _scope_stream(response, request_scope):
    """Send the body of a streaming response in the request's scope, and capture what it raises.

    The body is produced after get_response() has returned: under WSGI by the server, under ASGI
    by the handler, which reads a sync iterator in a worker thread.
    """
    if not getattr(response, 'streaming', False) or _is_file(response):
        return
    wrap = _scoped_async_stream if getattr(response, 'is_async', False) else _scoped_stream
    response.streaming_content = wrap(response.streaming_content, request_scope)


def _scoped_stream(content, request_scope):
    iterator = iter(content)
    while True:
        with scope.use(request_scope):
            try:
                chunk = next(iterator)
            except StopIteration:
                return
            except Exception as e:
                capture._capture_exception(e, mechanism='django', handled=False)
                raise
        yield chunk


async def _scoped_async_stream(content, request_scope):
    iterator = content.__aiter__()
    while True:
        with scope.use(request_scope):
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                return
            except Exception as e:
                capture._capture_exception(e, mechanism='django', handled=False)
                raise
        yield chunk


capture.hide_frames(_scoped_stream, _scoped_async_stream)


def _on_request_exception(sender, request=None, **kwargs):
    capture._capture_exception(None, mechanism='django', handled=False)


def _query_breadcrumb(cursor, sql):
    """Keep the statement, never its parameters. Its literals are replaced when an event is built
    (capture.sql_without_literals), not here on every query; the database says how to read a quote."""
    try:
        vendor = getattr(getattr(cursor, 'db', None), 'vendor', None)
        scope.add_breadcrumb(message=capture._safe_str(sql), category='query', type=capture.SQL_BREADCRUMB,
                             data={capture.SQL_VENDOR: vendor} if isinstance(vendor, str) else None)
    except Exception:
        pass


def _processor(request):
    def process(event):
        try:
            event['request'] = request_data(request)
        except Exception:
            pass
        try:
            route = transaction(request)
            if route:
                event.setdefault('transaction', route)
        except Exception:
            pass
        if monitorio.send_default_pii and 'user' not in event:
            web.set_user(event, user_data(request), request.META.get('HTTP_X_FORWARDED_FOR'),
                         request.META.get('REMOTE_ADDR'))
    return process


def transaction(request):
    match = getattr(request, 'resolver_match', None)
    route = getattr(match, 'route', None)
    if not route:
        return None
    if route.startswith('^') or '(?P<' in route:
        route = _REGEX_GROUP.sub(r'{\1}', route).lstrip('^').rstrip('$')
    else:
        route = _ROUTE_PARAM.sub(r'{\1}', route)
    return route if route.startswith('/') else '/' + route


def request_data(request):
    meta = request.META
    data = web.request('%s://%s%s' % (request.scheme, _host(request), request.path), request.method,
                       meta.get('QUERY_STRING', ''), request.headers.items(), meta.get('HTTP_COOKIE'),
                       meta.get('REMOTE_ADDR'), {key: meta[key] for key in ('SERVER_NAME', 'SERVER_PORT') if key in meta},
                       cookie_values=request.COOKIES if monitorio.send_default_pii else None)
    # the request body is personal data: only with send_default_pii, like cookies and the user
    post = request.__dict__.get('_post') if monitorio.send_default_pii else None
    if post:
        data['data'] = web.scrubbed({key: post.get(key) for key in post.keys()})
    return data


def _host(request):
    try:
        return request.get_host()
    except Exception:
        return request.META.get('SERVER_NAME', '')


def user_data(request):
    result = {}
    try:
        user = getattr(request, 'user', None)
        if user is not None and getattr(user, 'is_authenticated', False):
            result['id'] = str(user.pk)
            for field in ('username', 'email'):
                value = getattr(user, field, None)
                if value:
                    result[field] = str(value)
    except Exception:
        pass
    return result
