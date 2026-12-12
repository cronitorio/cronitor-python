"""Flask integration, installed by ``monitorio.init()`` when Flask is importable.

Requests run through the WSGI middleware, also for an app whose ``wsgi_app`` was wrapped in
other middleware before ``init()``. An exception Flask turns into a 500 is sent
as unhandled with the endpoint name as the transaction. The form or JSON body the app has
already parsed is sent only with ``monitorio.send_default_pii``.
"""
import contextvars
import functools

import monitorio
from . import capture, scope, web
from .wsgi import MonitorioWSGIMiddleware

_in_request = contextvars.ContextVar('monitorio_flask_request', default=False)


def install():
    import flask

    # Flask.__call__ is what a server calls, also when app.wsgi_app was replaced by middleware
    # (app.wsgi_app = ProxyFix(app.wsgi_app)) before init(). Flask.wsgi_app is what middleware
    # that was handed app.wsgi_app calls. Whichever runs first for a request opens its scope.
    _connect_signals(flask)
    for entry in ('__call__', 'wsgi_app'):
        setattr(flask.Flask, entry, _scoped(getattr(flask.Flask, entry)))


def _connect_signals(flask):
    """Connect both signals or neither. This runs before anything is patched, so a Flask
    without signals (older than 2.3 with no blinker installed) is left exactly as it was."""
    try:
        flask.request_started.connect(_on_request_started, weak=False)
        flask.got_request_exception.connect(_on_exception, weak=False)
    except Exception as e:
        try:
            flask.request_started.disconnect(_on_request_started)
        except Exception:
            pass
        raise RuntimeError('Flask signals cannot be used (%s). Flask older than 2.3 needs the blinker '
                           'package for them: pip install blinker' % e)


def _scoped(entry):
    @functools.wraps(entry)
    def scoped(self, environ, start_response):
        if _in_request.get():
            return entry(self, environ, start_response)
        app = functools.partial(_call_app, entry, self)
        return MonitorioWSGIMiddleware(app, mechanism='flask')(environ, start_response)
    capture.hide_frames(scoped)
    return scoped


def _call_app(entry, app, environ, start_response):
    token = _in_request.set(True)
    try:
        return entry(app, environ, start_response)
    finally:
        _in_request.reset(token)


capture.hide_frames(_call_app)


def _on_request_started(sender, **kwargs):
    if not _in_request.get():
        return
    import flask
    request = flask.request._get_current_object()
    scope.current().processors.append(lambda event: _add_flask_request(event, request))


def _on_exception(sender, exception=None, **kwargs):
    if exception is not None:
        capture._capture_exception(exception, mechanism='flask', handled=False)


def _add_flask_request(event, request):
    try:
        endpoint = request.endpoint
        if endpoint:
            event.setdefault('transaction', endpoint)
        if monitorio.send_default_pii:
            body = _parsed_body(request)
            if body is not None and isinstance(event.get('request'), dict):
                event['request']['data'] = body
            web.set_user(event, _login_user(), request.headers.get('X-Forwarded-For'), request.remote_addr)
    except Exception:
        pass


def _parsed_body(request):
    form = request.__dict__.get('form')
    if form:
        return web.scrubbed(form.to_dict())
    cached = getattr(request, '_cached_json', (Ellipsis, Ellipsis))
    parsed = next((value for value in cached if value is not Ellipsis), None)
    return web.scrubbed(parsed)


def _login_user():
    try:
        from flask_login import current_user
    except ImportError:
        return {}
    try:
        if not current_user.is_authenticated:
            return {}
        user = {'id': str(current_user.get_id())}
        for field in ('username', 'email'):
            value = getattr(current_user, field, None)
            if value:
                user[field] = str(value)
        return user
    except Exception:
        return {}
