"""Automatic capture installed by ``monitorio.init()``: uncaught exceptions in the main
thread and in other threads, log records, and outbound HTTP breadcrumbs."""
import http.client
import importlib
import logging
import sys
import threading

import monitorio
from . import capture, hosts, ingest, scope

_installed = set()
_local = threading.local()
INGEST_THREAD = 'monitorio-ingest'
MAX_LOG_PARAMS = 20
logger = logging.getLogger('monitorio')
ignored_loggers = {'monitorio'}
# access logs: every line holds the client address, so they are ignored unless send_default_pii is set
access_loggers = {'uvicorn.access', 'gunicorn.access', 'hypercorn.access', 'aiohttp.access', 'tornado.access',
                  'werkzeug'}


def install(django=None):
    _install_once('excepthook', _install_excepthook)
    _install_once('threading', _install_threading)
    _install_once('logging', _install_logging)
    _install_once('httplib', _install_httplib)
    if django or (django is None and _importable('django')):
        _install_framework('django', 'django')
    for name in ('flask', 'starlette'):
        if _importable(name):
            _install_framework(name, name)


def _install_once(name, installer):
    if name not in _installed:
        installer()
        _installed.add(name)


def _install_framework(name, module):
    """Install ``monitorio.<module>`` once; a framework that fails to import is skipped, not raised."""
    try:
        integration = importlib.import_module('monitorio.' + module)
        _install_once(name, integration.install)
    except Exception:
        logger.warning('monitorio: the %s integration was not installed', name, exc_info=True)


def _importable(name):
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _ours():
    return (threading.current_thread().name == INGEST_THREAD or getattr(_local, 'busy', False)
            or ingest.in_own_request())


def _ignored_logger(name):
    ignored = ignored_loggers if monitorio.send_default_pii else ignored_loggers | access_loggers
    return any(name == logger_name or name.startswith(logger_name + '.') for logger_name in ignored)


def _threshold(level):
    if isinstance(level, str):
        level = logging.getLevelName(level.upper())
    return level if isinstance(level, int) else None


# uncaught exceptions

def _install_excepthook():
    previous = sys.excepthook

    def excepthook(exc_type, exc_value, tb):
        if exc_value is not None and not isinstance(exc_value, KeyboardInterrupt):
            capture._capture_exception(exc_value, mechanism='excepthook', handled=False)
        return previous(exc_type, exc_value, tb)
    sys.excepthook = excepthook


def _install_threading():
    previous = threading.excepthook

    def excepthook(args):
        if args.exc_value is not None and not isinstance(args.exc_value, SystemExit):
            capture._capture_exception(args.exc_value, mechanism='threading', handled=False)
        return previous(args)
    threading.excepthook = excepthook


# logging

LEVELS = {logging.DEBUG: 'debug', logging.INFO: 'info', logging.WARNING: 'warning',
          logging.ERROR: 'error', logging.CRITICAL: 'fatal'}


def _level(levelno):
    for threshold in (logging.CRITICAL, logging.ERROR, logging.WARNING, logging.INFO):
        if levelno >= threshold:
            return LEVELS[threshold]
    return 'debug'


def _install_logging():
    original = logging.Logger.callHandlers

    def callHandlers(self, record):
        handle_record(record)
        return original(self, record)
    logging.Logger.callHandlers = callHandlers


def handle_record(record):
    """Send ERROR records as events and keep INFO records as breadcrumbs. Never raises."""
    try:
        name = capture._safe_str(record.name)
        if _ignored_logger(name) or _ours():
            return
    except Exception:
        return
    _local.busy = True
    try:
        event_level = _threshold(monitorio.log_event_level)
        breadcrumb_level = _threshold(monitorio.log_breadcrumb_level)
        if event_level is not None and record.levelno >= event_level:
            _record_event(record)
        if breadcrumb_level is not None and record.levelno >= breadcrumb_level:
            # capture.log_text() is applied to breadcrumbs of this type when an event is built, not here
            # for every line that is logged
            scope.add_breadcrumb(message=_formatted(record), category=name, level=_level(record.levelno),
                                 type=capture.LOG_BREADCRUMB)
    except Exception:
        pass
    finally:
        _local.busy = False


def _formatted(record):
    try:
        return record.getMessage()
    except Exception:
        return capture._safe_str(record.msg)


def _param(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = value if isinstance(value, str) else capture._safe_repr(value)
    return capture._truncate(text, capture.MAX_VALUE_LENGTH)


def _scrubbed_params(params, formatted, scrubbed):
    """``params`` without the credentials, and without ``send_default_pii`` the e-mail and IP addresses,
    that were replaced in the formatted message.

    A parameter that is a credential by its place only, as in ``'token=%s' % token``, is the text that
    stands in ``formatted`` and no longer in ``scrubbed``.
    """
    result = []
    for param in params:
        text = param if isinstance(param, str) else capture._safe_str(param)
        if scrubbed != formatted and text and text in formatted and text not in scrubbed:
            param = capture.log_text(text)
            if param == text:
                param = capture.FILTERED
        elif isinstance(param, str):
            param = capture.log_text(param)
        result.append(param)
    return result


def _record_event(record):
    params = record.args if isinstance(record.args, (tuple, list)) else ([record.args] if record.args else [])
    formatted = capture._truncate(_formatted(record), capture.MAX_MESSAGE_LENGTH + capture.MAX_VAR_LENGTH)
    scrubbed = capture.log_text(formatted)
    template = capture._truncate(capture._safe_str(record.msg), capture.MAX_MESSAGE_LENGTH + capture.MAX_VAR_LENGTH)
    fields = {
        'logger': record.name,
        'logentry': {
            'message': capture._truncate(capture.log_text(template), capture.MAX_MESSAGE_LENGTH),
            'params': _scrubbed_params([_param(p) for p in list(params)[:MAX_LOG_PARAMS]], formatted, scrubbed),
            'formatted': capture._truncate(scrubbed, capture.MAX_MESSAGE_LENGTH),
        },
    }
    level = _level(record.levelno)
    exc_info = record.exc_info
    if exc_info and exc_info[1] is not None:
        capture._capture_exception(exc_info, level=level, mechanism='logging', handled=True, fields=fields)
    else:
        capture._capture_message(fields['logentry']['formatted'], level=level, fields=fields)


# outbound HTTP

def _install_httplib():
    putrequest = http.client.HTTPConnection.putrequest
    getresponse = http.client.HTTPConnection.getresponse

    def patched_putrequest(self, method, url, *args, **kwargs):
        try:
            if url.startswith(('http://', 'https://')):
                full = url
            else:
                scheme = 'https' if isinstance(self, http.client.HTTPSConnection) else 'http'
                default = 443 if scheme == 'https' else 80
                port = '' if self.port in (None, default) else ':%s' % self.port
                full = '%s://%s%s%s' % (scheme, self.host, port, url)
            full = full.split('?', 1)[0]
            if not _telemetry(full) and not _ours():
                self._monitorio_request = (method, full)
        except Exception:
            pass
        return putrequest(self, method, url, *args, **kwargs)

    def patched_getresponse(self, *args, **kwargs):
        response = getresponse(self, *args, **kwargs)
        request = getattr(self, '_monitorio_request', None)
        if request is not None and not _ours():
            try:
                self._monitorio_request = None
                scope.add_breadcrumb(category='httplib', type='http', data={
                    'method': request[0], 'url': request[1], 'status_code': response.status})
            except Exception:
                pass
        return response

    def _telemetry(url):
        host = url.split('://', 1)[-1].split('/', 1)[0].rsplit('@', 1)[-1].split(':', 1)[0].lower()
        return (url.startswith(ingest.base_url()) or host in hosts.HOSTNAMES
                or host == 'monitor.io' or host.endswith('.monitor.io')
                or host == 'cronitor.io' or host.endswith('.cronitor.io'))

    http.client.HTTPConnection.putrequest = patched_putrequest
    http.client.HTTPConnection.getresponse = patched_getresponse
