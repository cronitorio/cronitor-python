"""Flask integration, installed by ``cronitor.init()`` when Flask is importable.

Requests run through the WSGI middleware. An exception Flask turns into a 500 is sent
as unhandled with the endpoint name as the transaction, and the form or JSON body when
the app has already parsed it.
"""
import contextvars
import functools

import cronitor
from . import capture, scope, web
from .wsgi import CronitorWSGIMiddleware

_in_request = contextvars.ContextVar('cronitor_flask_request', default=False)


def install():
    import flask

    flask_wsgi_app = flask.Flask.wsgi_app

    def wsgi_app(self, environ, start_response):
        app = functools.partial(_call_app, flask_wsgi_app, self)
        return CronitorWSGIMiddleware(app, mechanism='flask')(environ, start_response)
    flask.Flask.wsgi_app = wsgi_app
    capture.hide_frames(wsgi_app)
    flask.request_started.connect(_on_request_started, weak=False)
    flask.got_request_exception.connect(_on_exception, weak=False)


def _call_app(flask_wsgi_app, app, environ, start_response):
    token = _in_request.set(True)
    try:
        return flask_wsgi_app(app, environ, start_response)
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
        body = _parsed_body(request)
        if body is not None and isinstance(event.get('request'), dict):
            event['request']['data'] = body
        if cronitor.send_default_pii:
            web.set_user(event, _login_user(), request.headers.get('X-Forwarded-For'), request.remote_addr)
    except Exception:
        pass


def _parsed_body(request):
    form = request.__dict__.get('form')
    if form:
        return web.scrubbed(form.to_dict())
    cached = getattr(request, '_cached_json', (Ellipsis, Ellipsis))
    parsed = next((value for value in cached if value is not Ellipsis), None)
    if isinstance(parsed, dict):
        return web.scrubbed(parsed)
    return parsed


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
