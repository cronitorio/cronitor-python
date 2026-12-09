"""Automatic capture installed by ``cronitor.init()``: uncaught exceptions in the main
thread and in other threads, log records, and outbound HTTP breadcrumbs."""
import http.client
import logging
import sys
import threading

import cronitor
from . import capture, scope

_installed = set()
_local = threading.local()
INGEST_THREAD = 'cronitor-ingest'


def install(django=None):
    _install_once('excepthook', _install_excepthook)
    _install_once('threading', _install_threading)
    _install_once('logging', _install_logging)
    _install_once('httplib', _install_httplib)
    if django or (django is None and _importable('django')):
        from . import django as django_integration
        _install_once('django', django_integration.install)


def _install_once(name, installer):
    if name not in _installed:
        installer()
        _installed.add(name)


def _importable(name):
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _ours():
    return threading.current_thread().name == INGEST_THREAD or getattr(_local, 'busy', False)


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
        if name == 'cronitor' or name.startswith('cronitor.') or _ours():
            return
    except Exception:
        return
    _local.busy = True
    try:
        if cronitor.log_event_level is not None and record.levelno >= cronitor.log_event_level:
            _record_event(record)
        if cronitor.log_breadcrumb_level is not None and record.levelno >= cronitor.log_breadcrumb_level:
            scope.add_breadcrumb(message=_formatted(record), category=name, level=_level(record.levelno),
                                 type='log')
    except Exception:
        pass
    finally:
        _local.busy = False


def _formatted(record):
    try:
        return record.getMessage()
    except Exception:
        return capture._safe_str(record.msg)


def _record_event(record):
    params = record.args if isinstance(record.args, (tuple, list)) else ([record.args] if record.args else [])
    fields = {
        'logger': record.name,
        'logentry': {
            'message': capture._truncate(capture._safe_str(record.msg), capture.MAX_MESSAGE_LENGTH),
            'params': [capture._safe_repr(p) if not isinstance(p, (str, int, float)) else p for p in params],
            'formatted': capture._truncate(_formatted(record), capture.MAX_MESSAGE_LENGTH),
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
            self._cronitor_request = (method, full.split('?', 1)[0])
        except Exception:
            pass
        return putrequest(self, method, url, *args, **kwargs)

    def patched_getresponse(self, *args, **kwargs):
        response = getresponse(self, *args, **kwargs)
        request = getattr(self, '_cronitor_request', None)
        if request is not None and not _ours():
            try:
                self._cronitor_request = None
                scope.add_breadcrumb(category='httplib', type='http', data={
                    'method': request[0], 'url': request[1], 'status_code': response.status})
            except Exception:
                pass
        return response

    http.client.HTTPConnection.putrequest = patched_putrequest
    http.client.HTTPConnection.getresponse = patched_getresponse
