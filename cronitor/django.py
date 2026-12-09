"""Django integration, installed by ``cronitor.init()`` when Django is importable.

Each request runs in its own scope. An exception that escapes a view is sent with the
request, the user (only with ``cronitor.send_default_pii``) and the URL route as the
transaction. SQL queries become breadcrumbs.
"""
import re

import cronitor
from . import capture, integrations, scope

ALWAYS_FILTERED_HEADERS = frozenset(('authorization', 'proxy-authorization', 'cookie', 'set-cookie', 'x-api-key'))
IP_HEADERS = frozenset(('x-forwarded-for', 'x-real-ip', 'forwarded', 'cf-connecting-ip', 'true-client-ip', 'x-client-ip',
                        'x-cluster-client-ip'))
MAX_BODY_FIELDS = 100
_ROUTE_PARAM = re.compile(r'<(?:[^>:]+:)?([^>]+)>')
_REGEX_GROUP = re.compile(r'\(\?P<(\w+)>[^)]*\)')
IGNORED_LOGGERS = ('django.server', 'django.security.DisallowedHost')


def install():
    from django.core.handlers.base import BaseHandler
    from django.core.signals import got_request_exception
    from django.db.backends.utils import CursorWrapper

    get_response = BaseHandler.get_response

    def patched_get_response(self, request):
        with scope.isolated() as request_scope:
            request_scope.processors.append(_processor(request))
            return get_response(self, request)
    BaseHandler.get_response = patched_get_response

    get_response_async = getattr(BaseHandler, 'get_response_async', None)
    if get_response_async is not None:
        async def patched_get_response_async(self, request):
            with scope.isolated() as request_scope:
                request_scope.processors.append(_processor(request))
                return await get_response_async(self, request)
        BaseHandler.get_response_async = patched_get_response_async

    got_request_exception.connect(_on_request_exception, weak=False, dispatch_uid='cronitor')
    integrations.ignored_loggers.update(IGNORED_LOGGERS)

    execute, executemany = CursorWrapper.execute, CursorWrapper.executemany

    def patched_execute(self, sql, params=None):
        _query_breadcrumb(sql)
        return execute(self, sql, params)

    def patched_executemany(self, sql, param_list):
        _query_breadcrumb(sql)
        return executemany(self, sql, param_list)
    CursorWrapper.execute, CursorWrapper.executemany = patched_execute, patched_executemany


def _on_request_exception(sender, request=None, **kwargs):
    capture._capture_exception(None, mechanism='django', handled=False)


def _query_breadcrumb(sql):
    try:
        scope.add_breadcrumb(message=capture._safe_str(sql), category='query')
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
        if cronitor.send_default_pii and 'user' not in event:
            try:
                user = user_data(request)
                if user:
                    event['user'] = user
            except Exception:
                pass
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
    pii = cronitor.send_default_pii
    meta = request.META
    headers = {}
    for name, value in request.headers.items():
        lower = name.lower()
        if lower in ALWAYS_FILTERED_HEADERS or capture.is_sensitive(lower) or (not pii and lower in IP_HEADERS):
            headers[name] = capture.FILTERED
        else:
            headers[name] = value
    data = {
        'url': '%s://%s%s' % (request.scheme, _host(request), request.path),
        'method': request.method,
        'query_string': meta.get('QUERY_STRING', ''),
        'headers': headers,
        'env': {key: meta[key] for key in ('SERVER_NAME', 'SERVER_PORT') if key in meta},
    }
    if pii:
        if 'REMOTE_ADDR' in meta:
            data['env']['REMOTE_ADDR'] = meta['REMOTE_ADDR']
        data['cookies'] = _scrubbed(request.COOKIES)
    body = _body(request)
    if body is not None:
        data['data'] = body
    return data


def _host(request):
    try:
        return request.get_host()
    except Exception:
        return request.META.get('SERVER_NAME', '')


def _body(request):
    post = request.__dict__.get('_post')
    if not post:
        return None
    return _scrubbed({key: post.get(key) for key in list(post.keys())[:MAX_BODY_FIELDS]})


def _scrubbed(values):
    return {key: capture.FILTERED if capture.is_sensitive(key) else value for key, value in values.items()}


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
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    ip = forwarded.split(',')[0].strip() if forwarded else request.META.get('REMOTE_ADDR')
    if ip:
        result['ip_address'] = ip
    return result
