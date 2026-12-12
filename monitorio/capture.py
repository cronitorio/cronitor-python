"""Exception and message capture.

Events are bound to a monitor and a run with the reserved tags
``cronitor.monitor`` and ``cronitor.series``. Inside ``@monitorio.job`` both are
filled in automatically.
"""
import collections
import contextvars
import datetime
import decimal
import enum
import itertools
import linecache
import logging
import os
import platform
import random
import re
import socket
import stat
import sys
import sysconfig
import traceback
import types
import uuid
from collections import namedtuple

import monitorio
from . import ingest, scope

_log = logging.getLogger(__name__)

MONITOR_TAG = 'cronitor.monitor'
SERIES_TAG = 'cronitor.series'
# set on an exception once it is sent, to the id of its event
CAPTURED_ATTRIBUTE = '_monitorio_event_id'
# set on an exception once any capture has processed it, sent or dropped
SEEN_ATTRIBUTE = '_monitorio_seen'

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
# Source context is only read from a file with one of these endings, or from the script Python was started with.
SOURCE_SUFFIXES = ('.py', '.pyw')
# and only from a regular file of at most this size
MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_VARS = 50
MAX_VAR_LENGTH = 256
FILTERED = '[Filtered]'
# the type of a breadcrumb made from a log record
LOG_BREADCRUMB = 'log'
# the type of a breadcrumb that holds an SQL statement, and where its data names the database
SQL_BREADCRUMB = 'query'
SQL_VENDOR = 'db.system'
SENSITIVE_KEYS = ('password', 'passwd', 'pwd', 'secret', 'token', 'api_key', 'apikey', 'auth', 'credential',
                  'session', 'csrf', 'xsrf', 'cookie', 'private_key', 'access_key', 'accesskey', 'jwt', 'bearer',
                  'signature', 'dsn', 'card', 'cvv', 'cvc', 'iban', 'ssn')
# Short names of one-time codes. They are sensitive as a whole part of a name (otp, otp_code, user-pin,
# userPin) and not inside a word: "shipping" and "ping" hold "pin".
SENSITIVE_PARTS = frozenset(('otp', 'pin'))
# The code of an OAuth or sign-in redirect. Only as the whole name of a parameter, field, header or
# variable: status_code and postcode are not secrets.
SENSITIVE_NAMES = frozenset(('code',))
_CAMEL_BOUNDARY = re.compile(r'(?<=[a-z0-9])(?=[A-Z])')
_NAME_PARTS = re.compile(r'[^a-z0-9]+')
_CARD_NUMBER = re.compile(r'^\D?(\d[ -]?){12,18}\d\D?$')

EVENT_LEVELS = {
    'fatal': 'fatal', 'critical': 'fatal', 'error': 'error', 'warning': 'warning',
    'warn': 'warning', 'info': 'info', 'debug': 'debug',
}

JobContext = namedtuple('JobContext', ['monitor', 'series', 'env'])
_current_job = contextvars.ContextVar('monitorio_job', default=None)


def current_job():
    """The (monitor, series, env) of the enclosing ``@monitorio.job``, or None."""
    return _current_job.get()


def bind_job(monitor, series, env):
    """Bind captures in this context to a run. Returns a token for ``unbind_job``."""
    return _current_job.set(JobContext(monitor, series, env))


def unbind_job(token):
    _current_job.reset(token)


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
        _log.warning('Monitor.io could not capture an exception: %s', e)
        return None
    return _capture_exception(exc, monitor=monitor, series=series, env=env, mechanism=mechanism, handled=False)


# events

def _capture_exception(exc, monitor=None, series=None, level='error', tags=None, extra=None,
                       fingerprint=None, env=None, mechanism='generic', handled=True, fields=None):
    try:
        exc_info = _exc_info(exc)
        if exc_info is None:
            return None
        if mechanism != 'generic' and getattr(exc_info[1], SEEN_ATTRIBUTE, False):
            return getattr(exc_info[1], CAPTURED_ATTRIBUTE, None)
        _mark(exc_info[1], SEEN_ATTRIBUTE, True)
        if _ignored(exc_info[1]):
            return None
        event = _base_event(level, monitor, series, tags, extra, fingerprint, env)
        event.update(fields or {})
        event['exception'] = {'values': _exception_values(exc_info, mechanism, handled)}
        event_id = _submit_event(event, {'exc_info': exc_info})
        if event_id is not None:
            _mark(exc_info[1], CAPTURED_ATTRIBUTE, event_id)
        return event_id
    except Exception as e:
        _log.warning('Monitor.io could not capture an exception: %s', e)
        return None


def _capture_message(message, level='info', monitor=None, series=None, tags=None, extra=None,
                     fingerprint=None, env=None, fields=None):
    try:
        event = _base_event(level, monitor, series, tags, extra, fingerprint, env)
        event['message'] = {'formatted': event_text(message, MAX_MESSAGE_LENGTH)}
        event.update(fields or {})
        return _submit_event(event, {})
    except Exception as e:
        _log.warning('Monitor.io could not capture a message: %s', e)
        return None


def as_sample_rate(value):
    """``value`` as a rate from 0 to 1, or None when it is not one. A string, as read from the
    environment, counts when it holds a number."""
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return None
    return rate if 0 <= rate <= 1 else None


_reported_sample_rate = None


def _sample_rate():
    """The share of events to send. A ``monitorio.sample_rate`` that makes no sense samples nothing out."""
    global _reported_sample_rate
    value = monitorio.sample_rate
    if value is None:
        return 1.0
    rate = as_sample_rate(value)
    if rate is None:
        if _reported_sample_rate != repr(value):
            _reported_sample_rate = repr(value)
            _log.warning('Monitor.io ignores sample_rate=%r: it must be a number from 0 to 1.', value)
        return 1.0
    return rate


def _submit_event(event, hint):
    rate = _sample_rate()
    if rate < 1 and random.random() >= rate:
        return None
    before_send = monitorio.before_send
    if before_send is not None:
        event_id = event['event_id']
        try:
            event = before_send(event, hint)
        except Exception as e:
            # before_send is where an application scrubs its events: one that fails must not
            # let the unscrubbed event out
            _log.warning('Monitor.io before_send failed, the event was dropped: %s: %s', type(e).__name__, e)
            return None
        if not isinstance(event, dict):
            return None
        event.setdefault('event_id', event_id)
    if ingest.submit_event(event):
        return event['event_id']
    return None


def _ignored(exc_value):
    for entry in monitorio.ignore_errors or ():
        if isinstance(entry, str):
            if any(entry in (cls.__name__, '%s.%s' % (cls.__module__, cls.__qualname__))
                   for cls in type(exc_value).__mro__):
                return True
        elif isinstance(entry, type) and isinstance(exc_value, entry):
            return True
    return False


def is_sensitive(key):
    """True for the name of a header, query parameter, body field, cookie or variable whose value is never sent."""
    key = _safe_str(key)
    return key.lower() in SENSITIVE_NAMES or _has_sensitive_word(key)


def _has_sensitive_word(name):
    lower = name.lower()
    if any(word in lower for word in SENSITIVE_KEYS):
        return True
    if not any(part in lower for part in SENSITIVE_PARTS):
        return False
    return not SENSITIVE_PARTS.isdisjoint(_NAME_PARTS.split(_CAMEL_BOUNDARY.sub('_', name).lower()))


def _mark(exc_value, attribute, value):
    try:
        setattr(exc_value, attribute, value)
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
        _log.warning('Monitor.io capture_exception() expects an exception, got %s', type(exc).__name__)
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
    return monitor, series, env or monitorio.environment


def _base_event(level, monitor, series, tags, extra, fingerprint, env):
    user_tags = dict(scope.current().tags)
    user_tags.update(tags or {})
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
    }
    if fingerprint is not None:
        parts = [fingerprint] if isinstance(fingerprint, str) else list(fingerprint)[:MAX_FINGERPRINT_PARTS]
        event['fingerprint'] = [_truncate(_safe_str(part), MAX_FINGERPRINT_PART_LENGTH) for part in parts]
    if monitorio.release:
        event['release'] = _truncate(_safe_str(monitorio.release), MAX_FIELD_LENGTH)
    if env:
        event['environment'] = _truncate(_safe_str(env), MAX_FIELD_LENGTH)
    if monitorio._initialized:
        event['contexts'] = _default_contexts()
    return _scrub_breadcrumbs(scope.current().apply(event))


def _scrub_breadcrumbs(event):
    """Replace credentials in the breadcrumb messages of ``event``. The scope keeps its own breadcrumbs as they are."""
    breadcrumbs = event.get('breadcrumbs')
    values = breadcrumbs.get('values') if isinstance(breadcrumbs, dict) else None
    if values:
        event['breadcrumbs'] = dict(breadcrumbs, values=[_scrubbed_breadcrumb(crumb) for crumb in values])
    return event


def _scrubbed_breadcrumb(crumb):
    message = crumb.get('message') if isinstance(crumb, dict) else None
    if not isinstance(message, str):
        return crumb
    if crumb.get('type') == LOG_BREADCRUMB:
        if len(message) >= scope.MAX_BREADCRUMB_MESSAGE_LENGTH and not monitorio.send_default_pii:
            # the line was cut: drop its unfinished last word, which can be the first half of an address
            message = message[:message.rfind(' ') + 1] or message
        scrubbed = log_text(message)
    elif crumb.get('type') == SQL_BREADCRUMB:
        data = crumb.get('data')
        scrubbed = scrub_text(sql_without_literals(message, data.get(SQL_VENDOR) if isinstance(data, dict) else None))
    else:
        scrubbed = scrub_text(message)
    return crumb if scrubbed == crumb['message'] else dict(crumb, message=scrubbed)


_contexts = None


def _default_contexts():
    global _contexts
    if _contexts is None:
        _contexts = {
            'runtime': {'name': platform.python_implementation(), 'version': platform.python_version(),
                        'build': sys.version},
            'os': {'name': platform.system(), 'version': platform.release()},
        }
    return {name: dict(value) for name, value in _contexts.items()}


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
            'value': event_text(exc_value, MAX_VALUE_LENGTH),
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
    entries = [(frame, lineno) for frame, lineno in traceback.walk_tb(tb)
               if not _is_job_wrapper(frame) and frame.f_code not in _hidden_code]
    if len(entries) > MAX_FRAMES:
        half = MAX_FRAMES // 2
        entries = entries[:half] + entries[-half:]
    return [_frame(frame, lineno) for frame, lineno in entries]


_hidden_code = set()


def hide_frames(*functions):
    """Leave the frames of these wrapper functions out of captured stack traces."""
    _hidden_code.update(function.__code__ for function in functions)


def _is_job_wrapper(frame):
    """True for the frame of the function that ``@monitorio.job`` puts around the job."""
    return frame.f_code.co_name == 'wrapped' and frame.f_globals.get('__name__') == 'monitorio'


def _frame(frame, lineno):
    code = frame.f_code
    path = code.co_filename or '<unknown>'
    module = frame.f_globals.get('__name__')
    abs_path = path if path.startswith('<') else os.path.abspath(path)
    pre_context, context_line, post_context = _source_context(path, lineno, frame.f_globals)
    result = {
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
    if monitorio.include_local_variables:
        result['vars'] = _frame_vars(frame)
    return result


MAX_VAR_ITEMS = 10
MAX_VAR_DEPTH = 3
# The only types repr() is called on: it cannot run code of the application for them. For anything
# else repr() can be slow, raise, or do work: a lazy Django QuerySet runs its SQL query.
_PLAIN_TYPES = frozenset((type(None), bool, int, float, complex, range, datetime.datetime, datetime.date,
                          datetime.time, datetime.timedelta, decimal.Decimal, uuid.UUID))
_DICT_TYPES = (dict, collections.OrderedDict, collections.defaultdict)
_SEQUENCE_BRACKETS = {list: ('[', ']'), tuple: ('(', ')'), set: ('{', '}'), frozenset: ('frozenset({', '})'),
                      collections.deque: ('deque([', '])')}
_FUNCTION_TYPES = (types.FunctionType, types.BuiltinFunctionType, types.MethodType)
_CLIENT_ADDRESS_KEYS = frozenset(('remote_addr', 'client_ip', 'ip_address'))
_CREDENTIALS = re.compile(r'\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}', re.IGNORECASE)
# The userinfo of a URL, scheme://user:password@host: everything from "://" to the last "@" before the
# path. "/" ends the run, so no character is read from more than one "://" and the pattern is linear.
_URL_USERINFO = re.compile(r'''://[^\s/?#"'<>]*@''')
# The start of a ``name=value`` or ``"name": "value"`` pair: a name, then ``=`` or ``:``. A name is only
# tried where no name character comes before it, so each run of name characters is read once and the
# pattern is linear in the text. The value is matched apart from it, and only for a sensitive name.
_PAIR_NAME = re.compile(r'''(?<![\w.-])([\w.-]+)["']?\s*[:=]\s*["']?''')
_PAIR_VALUE = re.compile(r'''[^"'&\s,;{}]+''')


def _frame_vars(frame):
    result = {}
    for name, value in list(frame.f_locals.items())[:MAX_VARS]:
        name = _safe_str(name)
        try:
            text = _var_text(name, value, 0)
        except Exception:
            text = '<unrepresentable %s>' % type(value).__name__
        result[name] = _truncate(text, MAX_VAR_LENGTH)
    return result


def _var_text(key, value, depth):
    """A short text for a local variable, or for the item stored under ``key`` inside one.

    The value of a sensitive key is filtered at any depth, as in request data. A WSGI environ and an
    ASGI scope are never serialized. Only plain data is written like ``repr``; every other object,
    a request or a lazy QuerySet for example, is named by its type and never looked into.
    """
    if key is not None and _sensitive_key(key):
        return FILTERED
    kind = type(value)
    if kind is str:
        return _leaf(repr(scrub_text(value[:MAX_VAR_LENGTH])), len(value) > MAX_VAR_LENGTH)
    if kind in (bytes, bytearray):
        return _leaf(scrub_text(repr(value[:MAX_VAR_LENGTH])), len(value) > MAX_VAR_LENGTH)
    marker = _request_marker(value)
    if marker is not None:
        return marker
    if kind in _DICT_TYPES:
        if depth >= MAX_VAR_DEPTH:
            return '{...}'
        items = ['%s: %s' % (_var_text(None, name, depth + 1), _var_text(name, item, depth + 1))
                 for name, item in itertools.islice(value.items(), MAX_VAR_ITEMS)]
        return '{%s}' % _joined(items, len(value))
    if kind in _SEQUENCE_BRACKETS:
        opening, closing = _SEQUENCE_BRACKETS[kind]
        if depth >= MAX_VAR_DEPTH:
            return '%s...%s' % (opening, closing)
        members = list(itertools.islice(value, MAX_VAR_ITEMS))
        if kind in (list, tuple) and len(value) == 2 and _sensitive_key(members[0]):
            # a (name, value) pair, as in a list of headers
            items = [_var_text(None, members[0], depth + 1), FILTERED]
        else:
            items = [_var_text(None, item, depth + 1) for item in members]
        return '%s%s%s' % (opening, _joined(items, len(value)), closing)
    if kind in _PLAIN_TYPES:
        return _leaf(repr(value))
    return _type_text(value)


def _type_text(value):
    """What ``value`` is, without calling its ``repr``, ``str``, ``len`` or iterating it.

    Only ``type(value)`` is looked at: ``isinstance`` reads ``value.__class__``, which a lazy
    proxy such as Django's ``request.user`` answers by loading the object behind it.
    """
    kind = type(value)
    if issubclass(kind, type):
        return "<class '%s'>" % _qualified_name(value)
    if kind in _FUNCTION_TYPES:
        return '<function %s>' % _safe_str(getattr(value, '__qualname__', kind.__name__))
    if kind is types.ModuleType:
        return "<module '%s'>" % _safe_str(getattr(value, '__name__', '?'))
    if issubclass(kind, enum.Enum):
        return '<%s.%s>' % (kind.__name__, _safe_str(value.name))
    return '<%s>' % _qualified_name(kind)


def _qualified_name(cls):
    module = _type_module(cls)
    name = _safe_str(getattr(cls, '__name__', '?'))
    return '%s.%s' % (module, name) if isinstance(module, str) and module else name


def _leaf(text, cut=False):
    if _is_card_number(text):
        return FILTERED
    return text + '...' if cut else text


def _joined(items, total):
    return ', '.join(items + ['...'] if total > len(items) else items)


def _sensitive_key(key):
    if type(key) is bytes:
        key = key.decode('latin-1')
    if type(key) is not str:
        return False
    name = key.lower().replace('-', '_')
    if name.startswith('http_'):
        name = name[5:]
    if is_sensitive(name):
        return True
    if monitorio.send_default_pii:
        return False
    from . import web
    return name in _CLIENT_ADDRESS_KEYS or name.replace('_', '-') in web.IP_HEADERS


def _request_marker(value):
    if type(value) is dict:
        if 'wsgi.input' in value or 'wsgi.version' in value:
            return '<WSGI environ>'
        if value.get('type') in ('http', 'websocket', 'lifespan') and ('asgi' in value or 'headers' in value):
            return '<ASGI scope>'
    return None


def scrub_text(text):
    """``text`` with credentials (``Bearer ...``), the userinfo of URLs (``scheme://user:password@``) and
    the values of sensitive ``name=value`` or ``"name": "value"`` pairs replaced. For free text: exception
    values, messages, breadcrumbs, and strings that hold a raw header, query string or body.
    E-mail and IP addresses are not touched.
    The names are those of ``is_sensitive``; ``code`` counts only as a query parameter (``?code=``)."""
    text = _CREDENTIALS.sub(FILTERED, text)
    if '@' in text:
        text = _URL_USERINFO.sub('://%s@' % FILTERED, text)
    return _scrub_pairs(text)


# E-mail and IP addresses. Each pattern can only start where no character of its own kind comes before,
# and the IP patterns have bounded repeats, so all of them are linear in the text.
_EMAIL = re.compile(r'(?<![\w.%+-])[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9-])')
# four numbers with dots, not part of a longer dotted number: 1.2.3 and 1.2.3.4.5 are versions
_IPV4 = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w)(?!\.\d)')
_HEX_GROUP = '[0-9A-Fa-f]{1,4}'
_IPV6_FULL = re.compile(r'(?<![\w:])(?:%s:){7}%s(?![\w:])' % (_HEX_GROUP, _HEX_GROUP))
_IPV6_SHORT = re.compile(r'(?<![\w:])(?:%s(?::%s){0,6})?::(?:%s(?::%s){0,6})?(?![\w:])' % ((_HEX_GROUP,) * 4))


def mask_addresses(text):
    """``text`` with e-mail addresses and IPv4 and IPv6 addresses replaced.

    A time (``12:34:56``), a version (``1.2.3``) and a name in code (``Foo::Bar``, ``Dead::Beef``) are not
    addresses: the short form of IPv6 only counts with a digit in it or with three groups or more.
    """
    if '@' in text:
        text = _EMAIL.sub(FILTERED, text)
    if '.' in text:
        text = _IPV4.sub(FILTERED, text)
    if ':' in text:
        text = _IPV6_FULL.sub(FILTERED, text)
        if '::' in text:
            text = _IPV6_SHORT.sub(_masked_ipv6, text)
    return text


def _masked_ipv6(match):
    groups = [group for group in match.group(0).split(':') if group]
    if len(groups) >= 3 or any(char.isdigit() for group in groups for char in group):
        return FILTERED
    return match.group(0)


def log_text(text):
    """``text`` from the application's log as it may be sent: credentials replaced, and without
    ``send_default_pii`` e-mail and IP addresses too. A log line is written for the people who run the
    application, not for an error tracker, and often names who did what from where."""
    text = scrub_text(text)
    return text if monitorio.send_default_pii else mask_addresses(text)


def _sql_pattern(mysql=False, postgresql=False, oracle=False):
    """One pattern for all of a statement. What the group ``keep`` matches is sent, any other match becomes ``?``.

    No alternative can fail after a long match and then be tried again from the next character, so the
    pattern is linear in the text: a string takes the rest of the text where it does not end, and what is
    left of a comment or a quoted name that does not end is taken by the last alternative.
    """
    word = r'[^\W\d][\w$]*'                        # a keyword or a name: t1 and utf8mb4 are not numbers
    plain = [r"(?![nN]?[qQ]')" + word if oracle else word,
             r'`(?:[^`]|``)*`',                     # a quoted name
             r'[\s,()=<>*;%!|&+~^\[\]{}@]+',
             r'\.(?!\d)']
    if not mysql:
        plain.append(r'"(?:[^"]|"")*"')             # a quoted name; in MySQL a string
    comment = r'/\*%s(?:[^*/]|\*(?!/)|/(?!\*))*\*/' % ('(?!!)' if mysql else '')     # not one that holds "/*"
    keep = ['(?:%s)+' % '|'.join(plain),
            r'--(?=\s|\Z)[^\n]*' if mysql else r'--[^\n]*',
            comment,
            r'(?<![\w$])[:$?]\d+']                  # a numbered placeholder: :1, $1, ?1
    replace = [_sql_string("'"),
               r'\.?\d[\w.]*(?:(?<=[eE])[+-]\d+)?']     # a number: 42, 1.5, .5, 2e-10, 0x1F
    if mysql:
        keep.append(r'\#[^\n]*')
        replace.append(_sql_string('"'))
    if oracle:
        # q'[...]', q'{...}', q'!...!': the string ends at its own delimiter, so nothing after its start is sent
        replace.append(r"[nN]?[qQ]'[\s\S]*")
    if postgresql:
        replace.append(r'\$(?P<tag>(?:[^\W\d]\w*)?)\$[\s\S]*?(?:\$(?P=tag)\$|\Z)')      # $$...$$, $tag$...$tag$
    # a comment or a quoted name that does not end, a comment inside a comment: nothing after it is sent
    replace.append(r'(?:/\*%s|["`])[\s\S]*' % ('(?!!)' if mysql else ''))
    return re.compile('(?P<keep>%s)|%s' % ('|'.join(keep), '|'.join(replace)))


def _sql_string(quote):
    """A string in ``quote``. A doubled quote is part of it, and so is a backslash with the character after
    it. A quote after a backslash ends the string in one database and not in another (and in MySQL that
    is a setting): then, and where the string does not end, it takes the rest of the text."""
    return r'%(q)s(?:[^%(q)s\\]+|%(q)s%(q)s|\\[^%(q)s])*(?:%(q)s|[\s\S]*)' % {'q': quote}


_SQL = {None: _sql_pattern(), 'mysql': _sql_pattern(mysql=True), 'postgresql': _sql_pattern(postgresql=True),
        'oracle': _sql_pattern(oracle=True)}
SQL_LITERAL = '?'


def sql_without_literals(sql, vendor=None):
    """The SQL statement ``sql`` with its string and numeric literals replaced by ``?``.

    Names, keywords, placeholders (``%s``, ``?``, ``:name``, ``$1``) and comments are kept. ``vendor`` is
    the database as Django names it: in ``mysql`` a double quote starts a string and ``#`` a comment, in
    ``postgresql`` ``$$`` starts a string, in ``oracle`` ``q'`` does. Where the text can be read in two ways
    (a quote after a backslash, a comment in a comment) or a literal does not end, the rest of the
    statement is replaced. A string in double quotes, which SQLite accepts where no column has that name,
    is read as the name it should be, and kept.
    """
    return _SQL.get(vendor if isinstance(vendor, str) else None, _SQL[None]).sub(_sql_token, sql)


def _sql_token(match):
    return match.group('keep') or SQL_LITERAL


def event_text(value, limit):
    """``value`` as the text of an event (an exception value, a message), with credentials replaced, at most
    ``limit`` characters. The cut comes last, so that it does not hide the start of a credential from the
    patterns; a much longer text is first cut with room to spare, to bound the work."""
    return _truncate(scrub_text(_truncate(_safe_str(value), limit + MAX_VAR_LENGTH)), limit)


def _scrub_pairs(text):
    parts, done = [], 0
    for match in _PAIR_NAME.finditer(text):
        # a pair that starts inside a value that was just replaced is gone with it
        if match.start() < done or not (_has_sensitive_word(match.group(1)) or _is_query_parameter(text, match)):
            continue
        value = _PAIR_VALUE.match(text, match.end())
        if value is not None:
            parts.extend((text[done:match.end()], FILTERED))
            done = value.end()
    if not parts:
        return text
    parts.append(text[done:])
    return ''.join(parts)


def _is_query_parameter(text, match):
    """True for ``code=`` where a query string has its parameters: at the start or after ``?`` or ``&``.
    In a sentence, "status code: 502" or "exit code=1", the word is not a parameter and its value stays."""
    name = match.group(1)
    start = match.start()
    return (name.lower() in SENSITIVE_NAMES and match.end() - start == len(name) + 1 and text[match.end() - 1] == '='
            and (start == 0 or text[start - 1] in '?&'))


def _is_card_number(text):
    if len(text) > 40 or not _CARD_NUMBER.match(text):
        return False
    digits = [int(c) for c in text if c.isdigit()]
    total = 0
    for i, digit in enumerate(reversed(digits)):
        if i % 2:
            digit = digit * 2 - 9 if digit > 4 else digit * 2
        total += digit
    return total % 10 == 0


def _is_source(path):
    """True when the lines of ``path`` may be sent as source context.

    The name comes from the code object, and whoever compiles code chooses it: ``compile(text, name, 'exec')``.
    Flask's ``config.from_pyfile('settings.cfg')`` does that with a file of secrets. So a file is only read
    when it is Python source by its name (``*.py``, ``*.pyw``), or is the script Python was started with,
    which often has no extension; and only when it is a regular file of at most MAX_SOURCE_BYTES, because
    linecache reads all of it and a pipe or a device would never end.
    """
    if path.startswith('<') and path.endswith('>'):
        # not a file: linecache knows the lines only if the code that compiled them stored them there
        return True
    if not path.endswith(SOURCE_SUFFIXES) and not _is_main_script(path):
        return False
    try:
        status = os.stat(path)
    except OSError:
        # not on disk under this name (a module inside a zip): linecache asks the module's loader
        return True
    return stat.S_ISREG(status.st_mode) and status.st_size <= MAX_SOURCE_BYTES


def _is_main_script(path):
    main = getattr(sys.modules.get('__main__'), '__file__', None)
    return isinstance(main, str) and os.path.abspath(main) == os.path.abspath(path)


def _source_context(path, lineno, module_globals):
    try:
        lines = linecache.getlines(path, module_globals) if _is_source(path) else []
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
