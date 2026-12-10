"""Exception and message capture.

Events are bound to a monitor and a run with the reserved tags
``cronitor.monitor`` and ``cronitor.series``. Inside ``@cronitor.job`` both are
filled in automatically.
"""
import contextvars
import linecache
import logging
import os
import socket
import sys
import sysconfig
import traceback
import uuid
from collections import namedtuple

import cronitor
from . import ingest

_log = logging.getLogger(__name__)

MONITOR_TAG = 'cronitor.monitor'
SERIES_TAG = 'cronitor.series'
# set on an exception once it is sent, to the id of its event
CAPTURED_ATTRIBUTE = '_cronitor_event_id'

MAX_VALUE_LENGTH = 4000
MAX_MESSAGE_LENGTH = 4000
MAX_TAGS = 50
MAX_TAG_KEY_LENGTH = 64
MAX_TAG_VALUE_LENGTH = 400
MAX_FINGERPRINT_PARTS = 32
MAX_FINGERPRINT_PART_LENGTH = 1024
MAX_FIELD_LENGTH = 255
MAX_CHAINED_EXCEPTIONS = 10
MAX_FRAMES = 100
MAX_LINE_LENGTH = 1000
CONTEXT_LINES = 5

EVENT_LEVELS = {
    'fatal': 'fatal', 'critical': 'fatal', 'error': 'error', 'warning': 'warning',
    'warn': 'warning', 'info': 'info', 'debug': 'debug',
}

JobContext = namedtuple('JobContext', ['monitor', 'series', 'env'])
_current_job = contextvars.ContextVar('cronitor_job', default=None)


_current_trace = contextvars.ContextVar('cronitor_trace', default=None)
_process_trace = None


def current_trace_id():
    """The trace id that joins the errors and log lines of this context.

    A ``@cronitor.job`` run and a ``start_trace`` block each have their own; everything else in
    the process shares one.
    """
    global _process_trace
    trace_id = _current_trace.get()
    if trace_id is None:
        if _process_trace is None:
            _process_trace = uuid.uuid4().hex
        trace_id = _process_trace
    return trace_id


def start_trace(trace_id=None):
    """Give this context its own trace id, for example one per request. Returns a token for ``end_trace``."""
    return _current_trace.set(trace_id or uuid.uuid4().hex)


def end_trace(token):
    _current_trace.reset(token)


def current_job():
    """The (monitor, series, env) of the enclosing ``@cronitor.job``, or None."""
    return _current_job.get()


def bind_job(monitor, series, env):
    """Bind captures in this context to a run, with a trace of its own. Returns a token for ``unbind_job``."""
    return _current_job.set(JobContext(monitor, series, env)), start_trace()


def unbind_job(token):
    job_token, trace_token = token
    end_trace(trace_token)
    _current_job.reset(job_token)


# public API

def capture_exception(exc=None, *, monitor=None, series=None, level='error',
                      tags=None, extra=None, fingerprint=None):
    """Send an exception event. ``exc`` defaults to the exception being handled.

    Returns the event id, or None when nothing was sent.
    """
    return _capture_exception(exc, monitor=monitor, series=series, level=level,
                              tags=tags, extra=extra, fingerprint=fingerprint)


def capture_message(message, level='info', *, monitor=None, series=None,
                    tags=None, extra=None, fingerprint=None):
    """Send a message event. Returns the event id, or None when nothing was sent."""
    return _capture_message(message, level=level, monitor=monitor, series=series,
                            tags=tags, extra=extra, fingerprint=fingerprint)


def capture_unhandled(exc, monitor, series, env, mechanism):
    """Send an exception that escaped a monitored run. Does nothing until an ingest key is set."""
    try:
        if not ingest.configured():
            return None
        sent = getattr(exc, CAPTURED_ATTRIBUTE, None)
        if sent is not None:
            return sent
    except Exception as e:
        _log.warning('Cronitor could not capture an exception: %s', e)
        return None
    return _capture_exception(exc, monitor=monitor, series=series, env=env, mechanism=mechanism, handled=False)


# events

def _capture_exception(exc, monitor=None, series=None, level='error', tags=None, extra=None,
                       fingerprint=None, env=None, mechanism='generic', handled=True):
    try:
        exc_info = _exc_info(exc)
        if exc_info is None:
            return None
        event = _base_event(level, monitor, series, tags, extra, fingerprint, env)
        event['exception'] = {'values': _exception_values(exc_info, mechanism, handled)}
        event_id = _submit_event(event)
        if event_id is not None:
            _mark_captured(exc_info[1], event_id)
        return event_id
    except Exception as e:
        _log.warning('Cronitor could not capture an exception: %s', e)
        return None


def _capture_message(message, level='info', monitor=None, series=None, tags=None, extra=None,
                     fingerprint=None, env=None):
    try:
        event = _base_event(level, monitor, series, tags, extra, fingerprint, env)
        event['message'] = {'formatted': _truncate(_safe_str(message), MAX_MESSAGE_LENGTH)}
        return _submit_event(event)
    except Exception as e:
        _log.warning('Cronitor could not capture a message: %s', e)
        return None


def _submit_event(event):
    if ingest.submit_event(event):
        return event['event_id']
    return None


def _mark_captured(exc_value, event_id):
    try:
        setattr(exc_value, CAPTURED_ATTRIBUTE, event_id)
    except Exception:
        pass


def _exc_info(exc):
    if exc is None:
        exc_info = sys.exc_info()
    elif isinstance(exc, BaseException):
        exc_info = (type(exc), exc, exc.__traceback__)
    elif isinstance(exc, tuple) and len(exc) == 3:
        exc_info = exc
    else:
        _log.warning('Cronitor capture_exception() expects an exception, got %s', type(exc).__name__)
        return None
    if exc_info[0] is None or exc_info[1] is None:
        return None
    return exc_info


def _binding(monitor, series, env):
    """Resolve monitor, series and env: explicit values first, then the enclosing job."""
    job = _current_job.get()
    if job is not None and (monitor is None or monitor == job.monitor):
        monitor = job.monitor
        if series is None:
            series = job.series
        if env is None:
            env = job.env
    return monitor, series, env or cronitor.environment


def _base_event(level, monitor, series, tags, extra, fingerprint, env):
    user_tags = dict(tags or {})
    if monitor is None:
        monitor = user_tags.get(MONITOR_TAG)
    if series is None:
        series = user_tags.get(SERIES_TAG)
    monitor, series, env = _binding(monitor, series, env)

    bound = {}
    if monitor is not None:
        bound[MONITOR_TAG] = monitor
    if series is not None:
        bound[SERIES_TAG] = series
    event_tags = {}
    for key, value in list(bound.items()) + list(user_tags.items()):
        key = _truncate(_safe_str(key), MAX_TAG_KEY_LENGTH)
        if key in event_tags or len(event_tags) >= MAX_TAGS:
            continue
        event_tags[key] = _truncate(_safe_str(value), MAX_TAG_VALUE_LENGTH)

    event = {
        'event_id': uuid.uuid4().hex,
        'timestamp': ingest.format_timestamp(),
        'platform': 'python',
        'level': EVENT_LEVELS.get(_safe_str(level).lower(), 'error'),
        'server_name': _truncate(_hostname(), MAX_FIELD_LENGTH),
        'tags': event_tags,
        'extra': dict(extra or {}),
        'sdk': ingest.sdk_info(),
        'contexts': {'trace': {'trace_id': current_trace_id(), 'span_id': uuid.uuid4().hex[:16]}},
    }
    if fingerprint is not None:
        parts = [fingerprint] if isinstance(fingerprint, str) else list(fingerprint)[:MAX_FINGERPRINT_PARTS]
        event['fingerprint'] = [_truncate(_safe_str(part), MAX_FINGERPRINT_PART_LENGTH) for part in parts]
    if cronitor.release:
        event['release'] = _truncate(_safe_str(cronitor.release), MAX_FIELD_LENGTH)
    if env:
        event['environment'] = _truncate(_safe_str(env), MAX_FIELD_LENGTH)
    return event


def _walk_chain(exc_info):
    """Yield (type, value, tb) newest first.

    After each exception come the members of an exception group, then its
    __cause__ or, when that is not suppressed, its __context__.
    """
    seen = set()
    pending = [exc_info]
    while pending:
        exc_type, exc_value, tb = pending.pop()
        if exc_type is None or exc_value is None or id(exc_value) in seen:
            continue
        seen.add(id(exc_value))
        yield exc_type, exc_value, tb
        following = []
        members = getattr(exc_value, 'exceptions', None)
        if isinstance(members, (tuple, list)):
            following.extend(member for member in members if isinstance(member, BaseException))
        cause = exc_value.__cause__
        if cause is None and not exc_value.__suppress_context__:
            cause = exc_value.__context__
        if cause is not None:
            following.append(cause)
        pending.extend((type(exc), exc, exc.__traceback__) for exc in reversed(following))


def _exception_values(exc_info, mechanism, handled):
    chain = []
    for link in _walk_chain(exc_info):
        chain.append(link)
        if len(chain) >= MAX_CHAINED_EXCEPTIONS:
            break
    values = []
    for exc_type, exc_value, tb in reversed(chain):
        values.append({
            'type': getattr(exc_type, '__name__', _safe_str(exc_type)),
            'value': _truncate(_safe_str(exc_value), MAX_VALUE_LENGTH),
            'module': _type_module(exc_type),
            'mechanism': {'type': mechanism, 'handled': handled},
            'stacktrace': {'frames': _frames(tb)},
        })
    return values


def _type_module(exc_type):
    module = getattr(exc_type, '__module__', None)
    if module in ('builtins', '__builtin__', 'exceptions'):
        return None
    return module


def _frames(tb):
    """Frames oldest first, the crash site last. Very deep stacks keep both ends."""
    entries = [(frame, lineno) for frame, lineno in traceback.walk_tb(tb) if not _is_job_wrapper(frame)]
    if len(entries) > MAX_FRAMES:
        half = MAX_FRAMES // 2
        entries = entries[:half] + entries[-half:]
    return [_frame(frame, lineno) for frame, lineno in entries]


def _is_job_wrapper(frame):
    """True for the frame of the function that ``@cronitor.job`` puts around the job."""
    return frame.f_code.co_name == 'wrapped' and frame.f_globals.get('__name__') == 'cronitor'


def _frame(frame, lineno):
    code = frame.f_code
    path = code.co_filename or '<unknown>'
    module = frame.f_globals.get('__name__')
    abs_path = path if path.startswith('<') else os.path.abspath(path)
    pre_context, context_line, post_context = _source_context(path, lineno, frame.f_globals)
    return {
        'filename': _filename_for_module(module, abs_path),
        'abs_path': abs_path,
        'function': code.co_name,
        'module': module,
        'lineno': lineno,
        'context_line': context_line,
        'pre_context': pre_context,
        'post_context': post_context,
        'in_app': _in_app(abs_path),
    }


def _source_context(path, lineno, module_globals):
    try:
        lines = linecache.getlines(path, module_globals)
    except Exception:
        lines = []
    if not lines or not lineno or lineno > len(lines):
        return [], None, []
    index = lineno - 1
    clean = [_truncate(line.rstrip('\r\n'), MAX_LINE_LENGTH) for line in
             lines[max(0, index - CONTEXT_LINES):index + CONTEXT_LINES + 1]]
    offset = index - max(0, index - CONTEXT_LINES)
    return clean[:offset], clean[offset], clean[offset + 1:]


def _filename_for_module(module, abs_path):
    """A path relative to the top-level package, like Sentry, e.g. myapp/jobs/nightly.py."""
    if not module or abs_path.startswith('<'):
        return abs_path
    try:
        if abs_path.endswith('.pyc'):
            abs_path = abs_path[:-1]
        base_module = module.split('.', 1)[0]
        if base_module == module:
            return os.path.basename(abs_path)
        base_path = getattr(sys.modules.get(base_module), '__file__', None)
        if not base_path:
            return abs_path
        return abs_path.split(base_path.rsplit(os.sep, 2)[0], 1)[-1].lstrip(os.sep)
    except Exception:
        return abs_path


_stdlib_prefixes = None


def _library_prefixes():
    global _stdlib_prefixes
    if _stdlib_prefixes is None:
        prefixes = set()
        paths = sysconfig.get_paths()
        for name in ('stdlib', 'platstdlib'):
            path = paths.get(name)
            if path:
                for candidate in (path, os.path.realpath(path)):
                    prefixes.add(candidate.rstrip(os.sep) + os.sep)
        _stdlib_prefixes = tuple(prefixes)
    return _stdlib_prefixes


def _in_app(abs_path):
    if abs_path.startswith('<'):
        return not abs_path.startswith('<frozen')
    if 'site-packages' in abs_path or 'dist-packages' in abs_path:
        return False
    return not abs_path.startswith(_library_prefixes())


# helpers

def _hostname():
    try:
        return socket.gethostname()
    except Exception:
        return ''


def _truncate(value, length):
    return value if len(value) <= length else value[:length]


def _safe_str(value):
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return _safe_repr(value)


def _safe_repr(value):
    try:
        return repr(value)
    except Exception:
        return '<unrepresentable %s>' % type(value).__name__
