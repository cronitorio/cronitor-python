"""User, tags, extra, contexts and breadcrumbs attached to every captured event.

The main thread uses the process-wide scope. Every other thread starts with its own
copy of it, without breadcrumbs, so what a thread sets does not leak into other threads.
``isolated()`` gives the current context (a request, a task) its own copy in the same way.
"""
import contextlib
import contextvars
import functools
import logging
import threading
from collections import deque

import monitorio
from . import ingest

MAX_BREADCRUMB_MESSAGE_LENGTH = 1000
_log = logging.getLogger(__name__)


class Scope(object):
    def __init__(self):
        self.user = None
        self.tags = {}
        self.extra = {}
        self.contexts = {}
        self.breadcrumbs = deque()
        self.processors = []
        self.fallbacks = []

    def copy(self):
        scope = Scope()
        scope.user = dict(self.user) if self.user else self.user
        scope.tags = dict(self.tags)
        scope.extra = dict(self.extra)
        scope.contexts = dict(self.contexts)
        scope.breadcrumbs = deque(self.breadcrumbs)
        scope.processors = list(self.processors)
        scope.fallbacks = list(self.fallbacks)
        return scope

    def apply(self, event):
        """Merge into ``event``; extra already on the event wins. Tags are merged by the caller."""
        if self.user and 'user' not in event:
            event['user'] = dict(self.user)
        if self.extra:
            event['extra'] = {**self.extra, **event.get('extra', {})}
        if self.contexts:
            event['contexts'] = {**event.get('contexts', {}), **self.contexts}
        if self.breadcrumbs:
            event['breadcrumbs'] = {'values': list(self.breadcrumbs)}
        for processor in self.processors:
            processor(event)
        for fallback in self.fallbacks:
            fallback(event)
        return event


_global_scope = Scope()
_current = contextvars.ContextVar('monitorio_scope', default=None)


def _max_breadcrumbs():
    try:
        return max(0, int(getattr(monitorio, 'max_breadcrumbs', 100)))
    except (TypeError, ValueError):
        return 100


def current():
    scope = _current.get()
    if scope is None:
        if threading.current_thread() is threading.main_thread():
            return _global_scope
        scope = _fresh_copy(_global_scope)
        _current.set(scope)
    return scope


def _fresh_copy(scope):
    copied = scope.copy()
    copied.breadcrumbs.clear()
    return copied


def _never_raises(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            func(*args, **kwargs)
        except Exception as e:
            _log.warning('Monitor.io %s() failed: %s', func.__name__, e)
    return wrapper


def fresh():
    """A copy of the current scope with no breadcrumbs yet, for one request or task."""
    return _fresh_copy(current())


@contextlib.contextmanager
def use(request_scope):
    """Run the block with ``request_scope`` as the current scope."""
    token = _current.set(request_scope)
    try:
        yield request_scope
    finally:
        _restore(token, request_scope)


def _restore(token, request_scope):
    try:
        _current.reset(token)
    except (ValueError, RuntimeError):
        # The block is being left in another context than it was entered in: a generator
        # finished on another thread, or the two halves of a FastAPI ``yield`` dependency.
        # The token is of no use here, and raising would fail the caller's request.
        if _current.get() is request_scope:
            previous = token.old_value
            _current.set(None if previous is contextvars.Token.MISSING else previous)


def isolated():
    """Run the block with its own copy of the current scope and no breadcrumbs yet."""
    return use(fresh())


def enter(request_scope):
    """Make ``request_scope`` current until ``leave(token)``, for work spread over callbacks."""
    return _current.set(request_scope)


@_never_raises
def leave(token):
    _current.reset(token)


@_never_raises
def set_user(user):
    """``user`` is a dict such as ``{'id': ..., 'email': ..., 'username': ...}``, or None to clear it."""
    current().user = dict(user) if user else None


@_never_raises
def set_tag(key, value):
    current().tags[key] = value


@_never_raises
def set_extra(key, value):
    current().extra[key] = value


@_never_raises
def set_context(key, value):
    current().contexts[key] = value


@_never_raises
def add_breadcrumb(message=None, category=None, level='info', type='default', data=None, timestamp=None):
    crumb = {'timestamp': timestamp or ingest.format_timestamp(), 'type': type, 'level': level}
    if message is not None:
        crumb['message'] = str(message)[:MAX_BREADCRUMB_MESSAGE_LENGTH]
    if category is not None:
        crumb['category'] = category
    if data:
        crumb['data'] = data
    breadcrumbs = current().breadcrumbs
    breadcrumbs.append(crumb)
    limit = _max_breadcrumbs()
    while len(breadcrumbs) > limit:
        breadcrumbs.popleft()
