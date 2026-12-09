"""User, tags, extra, contexts and breadcrumbs attached to every captured event.

The process-wide scope applies everywhere. ``isolated()`` gives the current context
(a request, a task) its own copy, so what it sets does not leak into other contexts.
"""
import contextlib
import contextvars
from collections import deque

import cronitor
from . import ingest

MAX_BREADCRUMB_MESSAGE_LENGTH = 1000


class Scope(object):
    def __init__(self):
        self.user = None
        self.tags = {}
        self.extra = {}
        self.contexts = {}
        self.breadcrumbs = deque()
        self.processors = []

    def copy(self):
        scope = Scope()
        scope.user = dict(self.user) if self.user else self.user
        scope.tags = dict(self.tags)
        scope.extra = dict(self.extra)
        scope.contexts = dict(self.contexts)
        scope.breadcrumbs = deque(self.breadcrumbs)
        scope.processors = list(self.processors)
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
        return event


_global_scope = Scope()
_current = contextvars.ContextVar('cronitor_scope', default=None)


def _max_breadcrumbs():
    try:
        return max(0, int(getattr(cronitor, 'max_breadcrumbs', 100)))
    except (TypeError, ValueError):
        return 100


def current():
    scope = _current.get()
    return _global_scope if scope is None else scope


@contextlib.contextmanager
def isolated():
    """Run the block with its own copy of the current scope and no breadcrumbs yet."""
    isolated_scope = current().copy()
    isolated_scope.breadcrumbs.clear()
    token = _current.set(isolated_scope)
    try:
        yield current()
    finally:
        _current.reset(token)


def set_user(user):
    """``user`` is a dict such as ``{'id': ..., 'email': ..., 'username': ...}``, or None to clear it."""
    current().user = dict(user) if user else None


def set_tag(key, value):
    current().tags[key] = value


def set_extra(key, value):
    current().extra[key] = value


def set_context(key, value):
    current().contexts[key] = value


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
