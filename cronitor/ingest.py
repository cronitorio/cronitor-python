"""Envelope encoding and background transport for exception and message events.

Payloads use the Sentry envelope format and are posted to ``/e`` on
``cronitor.ingest_url``, authenticated with ``cronitor.ingest_key``.
Sending happens on one daemon thread with a bounded queue, so callers are never
blocked by the network and never see a transport error.
"""
import atexit
import gzip
import json
import logging
import math
import os
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import cronitor
from ._version import __version__

logger = logging.getLogger(__name__)

DEFAULT_INGEST_URL = 'https://cronitor.link'
SDK_NAME = 'cronitor-python'
SDK_VERSION = __version__

MAX_QUEUE_SIZE = 1000
DEFAULT_INGEST_TIMEOUT = 5
SEND_RETRIES = 1
MAX_RETRY_AFTER = 60.0
ATEXIT_FLUSH_TIMEOUT = 2.0
# the server drops event items over 1 MB; oversized events are trimmed to this
MAX_EVENT_BYTES = 900 * 1024
TRIMMED_FRAMES = 20

EVENT_CONTENT_TYPE = 'application/json'
LOG_CONTENT_TYPE = 'application/vnd.sentry.items.log+json'
# log records wait at most this long for more records to share their envelope
LOG_LINGER_SECONDS = 2.0
MAX_LOG_BATCH = 100
# log records are refused once the queue is this full, so they cannot crowd out events
LOG_QUEUE_SHARE = 0.8

_start_lock = threading.Lock()


def _reset_after_fork():
    # a lock held by another thread at fork time stays locked forever in the child
    global _start_lock
    _start_lock = threading.Lock()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_reset_after_fork)


def base_url():
    """The URL that telemetry pings are sent under: ``cronitor.ingest_url`` with a scheme and no trailing slash."""
    raw = (cronitor.ingest_url or DEFAULT_INGEST_URL).strip() or DEFAULT_INGEST_URL
    if '://' not in raw:
        raw = 'https://' + raw
    return raw.rstrip('/')


def timeout_seconds(value):
    """``value`` in seconds when it is a positive number, else the default."""
    seconds = _seconds(value)
    return seconds if seconds is not None and seconds > 0 else DEFAULT_INGEST_TIMEOUT


def ingest_timeout():
    """Seconds allowed for one request to the ingest host, a ping or an envelope."""
    return timeout_seconds(cronitor.ingest_timeout)


def credentials_from_key(key, ingest_url=None):
    """Build ``(ingest_key, envelope_url, internal_dsn)`` from an ingest key and host."""
    if not key or not isinstance(key, str):
        return None
    key = key.strip()
    # an ingest key is a bare token, never a URL or a DSN
    if not key or '/' in key or '@' in key:
        return None
    raw = ingest_url if ingest_url is not None else cronitor.ingest_url
    raw = (raw or DEFAULT_INGEST_URL).strip()
    if not raw:
        raw = DEFAULT_INGEST_URL
    if '://' not in raw:
        raw = 'https://' + raw
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    host = '[{}]'.format(parsed.hostname) if ':' in parsed.hostname else parsed.hostname
    netloc = '{}:{}'.format(host, port) if port is not None else host
    path = parsed.path.strip('/')
    prefix = '/' + path if path else ''
    url = '{}://{}{}/e'.format(parsed.scheme, netloc, prefix)
    public_dsn = '{}://{}@{}{}/1'.format(parsed.scheme, key, netloc, prefix)
    return key, url, public_dsn


def sdk_info():
    return {'name': SDK_NAME, 'version': SDK_VERSION}


def auth_header(ingest_key):
    return 'Sentry sentry_key={}, sentry_version=7, sentry_client={}/{}'.format(ingest_key, SDK_NAME, SDK_VERSION)


def request_headers(ingest_key):
    return {
        'Content-Type': 'application/x-sentry-envelope',
        'Content-Encoding': 'gzip',
        'User-Agent': 'cronitor-python',
        'X-Sentry-Auth': auth_header(ingest_key),
    }


def format_timestamp(value=None):
    """RFC 3339 in UTC with microseconds and a Z suffix."""
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _json_default(value):
    try:
        return repr(value)
    except Exception:
        return '<unrepresentable %s>' % type(value).__name__


def _json_safe(value, depth=0):
    """Copy of value with NaN/Infinity as strings and nesting (and so cycles) cut at 10 levels."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, (dict, list, tuple)) and depth >= 10:
        return _json_default(value)
    if isinstance(value, dict):
        return {k: _json_safe(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v, depth + 1) for v in value]
    return value


def _dumps(obj, allow_nan):
    return json.dumps(obj, default=_json_default, ensure_ascii=False, separators=(',', ':'),
                      skipkeys=True, allow_nan=allow_nan)


def json_bytes(obj):
    """Strict JSON (no NaN or Infinity) as UTF-8. Values json cannot encode become their repr."""
    try:
        text = _dumps(obj, allow_nan=False)
    except ValueError:
        # a non-finite float or a circular reference somewhere in user data
        text = _dumps(_json_safe(obj), allow_nan=False)
    # 'replace' turns lone surrogates (undecodable bytes in paths or messages) into '?'
    return text.encode('utf-8', 'replace')


def serialize_envelope(headers, items):
    """Build envelope bytes from a header dict and (item_header, payload_bytes) pairs.

    Every item header gets a ``length`` equal to the payload's byte length.
    """
    parts = [json_bytes(headers), b'\n']
    for item_headers, payload in items:
        item_headers = dict(item_headers, length=len(payload))
        parts.extend([json_bytes(item_headers), b'\n', payload, b'\n'])
    return b''.join(parts)


def event_bytes(event):
    """The event as JSON bytes, trimmed to at most MAX_EVENT_BYTES when possible.

    An oversized event loses, until it fits: every frame's source context, then
    ``extra``, then all but the last 20 frames of each exception.
    ``extra['_trimmed']`` says what was dropped. The caller's dict is not changed.
    """
    payload = json_bytes(event)
    if len(payload) <= MAX_EVENT_BYTES:
        return payload
    try:
        event = dict(event)
        dropped = []
        for note, trim in _EVENT_TRIMS:
            if not trim(event):
                continue
            dropped.append(note)
            extra = event.get('extra')
            extra = dict(extra) if isinstance(extra, dict) else {}
            extra['_trimmed'] = '%s: event over %d KB' % ('; '.join(dropped), MAX_EVENT_BYTES // 1024)
            event['extra'] = extra
            payload = json_bytes(event)
            if len(payload) <= MAX_EVENT_BYTES:
                break
    except Exception as e:
        logger.warning('Cronitor could not trim an oversized event: %s', e)
    return payload


def _own_frames(event):
    """Give event its own copies of the exception values and frames, and return the frame lists."""
    exception = event.get('exception') or {}
    values, frame_lists = [], []
    for value in exception.get('values') or []:
        stacktrace = value.get('stacktrace') or {}
        if stacktrace.get('frames'):
            frames = [dict(frame) for frame in stacktrace['frames']]
            value = dict(value, stacktrace=dict(stacktrace, frames=frames))
            frame_lists.append(frames)
        values.append(value)
    if values:
        event['exception'] = dict(exception, values=values)
    return frame_lists


def _drop_source_context(event):
    dropped = False
    for frames in _own_frames(event):
        for frame in frames:
            for key in ('pre_context', 'post_context'):
                if key in frame:
                    del frame[key]
                    dropped = True
    return dropped


def _drop_extra(event):
    extra = event.get('extra')
    if not isinstance(extra, dict) or all(key == '_trimmed' for key in extra):
        return False
    event['extra'] = {}
    return True


def _keep_last_frames(event):
    cut = False
    for frames in _own_frames(event):
        if len(frames) > TRIMMED_FRAMES:
            del frames[:-TRIMMED_FRAMES]
            cut = True
    return cut


_EVENT_TRIMS = (
    ('source context dropped', _drop_source_context),
    ('extra dropped', _drop_extra),
    ('frames cut to the last %d per exception' % TRIMMED_FRAMES, _keep_last_frames),
)


def event_envelope(payload, event_id, sent_at=None, dsn=None):
    headers = {'event_id': event_id, 'sent_at': format_timestamp(sent_at), 'sdk': sdk_info()}
    if dsn:
        headers['dsn'] = dsn
    item = {'type': 'event', 'content_type': EVENT_CONTENT_TYPE}
    return serialize_envelope(headers, [(item, payload)])


def log_envelope(records, sent_at=None, dsn=None):
    headers = {'sent_at': format_timestamp(sent_at), 'sdk': sdk_info()}
    if dsn:
        headers['dsn'] = dsn
    item = {'type': 'log', 'item_count': len(records), 'content_type': LOG_CONTENT_TYPE}
    return serialize_envelope(headers, [(item, json_bytes({'items': records}))])


def _seconds(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) else None


def _retry_after(response):
    """Seconds to stop sending after a 429, at most MAX_RETRY_AFTER.

    As in Sentry's SDKs, X-Sentry-Rate-Limits wins over Retry-After; the first
    field of its first entry is the retry-after in seconds. With neither, the maximum.
    """
    headers = getattr(response, 'headers', None) or {}
    delay = None
    limits = headers.get('X-Sentry-Rate-Limits')
    if limits:
        delay = _seconds(limits.split(',')[0].split(':')[0])
    if delay is None:
        delay = _seconds(headers.get('Retry-After'))
    if delay is None:
        delay = MAX_RETRY_AFTER
    return max(0.0, min(delay, MAX_RETRY_AFTER))


class Transport(object):
    """Sends envelopes from a single daemon thread.

    ``send(url, data, headers, timeout)`` performs the HTTP request and returns a
    response with ``status_code`` and ``headers``; it is injectable for tests.
    ``dropped`` counts the items lost to a full queue or to a rate limit.
    """

    def __init__(self, send=None, maxsize=MAX_QUEUE_SIZE):
        self._send = send or self._http_send
        self._maxsize = maxsize
        self._session = None
        self._queue = None
        self._thread = None
        self._pid = None
        self._rate_limited_until = 0.0
        self._reported_rate_limit = False
        self._reported_missing_key = False
        self._reported_invalid_key = False
        self._reported_rejected_key = False
        self._reported_send_failure = False
        self.dropped = 0

    # caller side

    def submit_event(self, event):
        """Queue one event dict. Returns False when it was not queued."""
        credentials = self._credentials()
        if credentials is None:
            return False
        ingest_key, url, public_dsn = credentials
        return self._put(('event', url, ingest_key, public_dsn, event['event_id'], event_bytes(event)))

    def submit_log(self, record):
        """Queue one log record dict. Returns False when it was not queued."""
        credentials = self._credentials()
        if credentials is None:
            return False
        if self._queue is not None and self._queue.qsize() >= self._maxsize * LOG_QUEUE_SHARE:
            self.dropped += 1
            return False
        ingest_key, url, public_dsn = credentials
        return self._put(('log', url, ingest_key, public_dsn, record))

    def flush(self, timeout=2.0):
        """Wait up to ``timeout`` seconds for queued items to be sent."""
        if self._thread is None or self._pid != os.getpid() or not self._thread.is_alive():
            return True
        deadline = time.monotonic() + timeout
        done = threading.Event()
        try:
            self._queue.put(('flush', done), timeout=timeout)
        except queue.Full:
            return False
        return done.wait(max(0.0, deadline - time.monotonic()))

    def _credentials(self):
        """``(ingest_key, envelope_url, dsn)`` from the current settings, or None when they cannot be used."""
        if not cronitor.ingest_key:
            if not self._reported_missing_key:
                self._reported_missing_key = True
                logger.error('No ingest_key detected. Set cronitor.ingest_key to capture exceptions and messages.')
            return None
        credentials = credentials_from_key(cronitor.ingest_key, cronitor.ingest_url)
        if credentials is None and not self._reported_invalid_key:
            self._reported_invalid_key = True
            logger.error('Invalid cronitor.ingest_key or cronitor.ingest_url.')
        return credentials

    def _put(self, item):
        try:
            self._ensure_worker()
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 1000 == 0:
                logger.warning('Cronitor ingest queue is full, %d item(s) dropped so far.', self.dropped)
            return False
        except Exception as e:
            logger.warning('Cronitor could not queue an item: %s', e)
            return False

    def _ensure_worker(self):
        pid = os.getpid()
        if self._pid == pid and self._thread is not None and self._thread.is_alive():
            return
        with _start_lock:
            if self._pid == pid and self._thread is not None and self._thread.is_alive():
                return
            if self._pid != pid or self._queue is None:
                # first use, or a forked child: items queued by the parent are not ours to send
                self._queue = queue.Queue(maxsize=self._maxsize)
            if self._pid != pid:
                # nor is its keep-alive session: the sockets are shared with the parent, and a
                # connection pool lock held by a parent thread at fork time is never released
                self._session = None
                self._rate_limited_until = 0.0
            thread = threading.Thread(target=self._run, args=(self._queue,), name='cronitor-ingest')
            thread.daemon = True
            thread.start()
            self._thread = thread
            self._pid = pid
        _register_atexit()

    # worker side

    def _run(self, q):
        # log records for one destination, held until the batch is full or LOG_LINGER_SECONDS old
        batch, deadline = None, 0.0
        while True:
            try:
                item = q.get(timeout=max(0.0, deadline - time.monotonic())) if batch else q.get()
            except queue.Empty:
                batch = self._send_logs(batch)
                continue
            try:
                kind = item[0]
                if kind == 'event':
                    _, url, ingest_key, public_dsn, event_id, payload = item
                    self._deliver(url, ingest_key, event_envelope(payload, event_id, dsn=public_dsn))
                elif kind == 'log':
                    destination, record = item[1:4], item[4]
                    if batch is not None and batch[0] != destination:
                        batch = self._send_logs(batch)
                    if batch is None:
                        batch, deadline = (destination, []), time.monotonic() + LOG_LINGER_SECONDS
                    batch[1].append(record)
                    if len(batch[1]) >= MAX_LOG_BATCH:
                        batch = self._send_logs(batch)
                elif kind == 'flush':
                    batch = self._send_logs(batch)
                    item[1].set()
            except Exception as e:
                batch = None
                logger.warning('Cronitor could not send an envelope: %s', e)
            finally:
                q.task_done()

    def _send_logs(self, batch):
        """Send a batch of log records as one envelope. Returns None, the empty batch."""
        if batch:
            (url, ingest_key, public_dsn), records = batch
            self._deliver(url, ingest_key, log_envelope(records, dsn=public_dsn), count=len(records))
        return None

    def _deliver(self, url, ingest_key, body, count=1):
        """Send one envelope holding ``count`` items, or drop it while rate limited."""
        left = self._rate_limited_until - time.monotonic()
        if left > 0:
            # dropped rather than waited out, so the items queued behind it are not
            # delayed into the exit flush and lost there
            self.dropped += count
            if not self._reported_rate_limit:
                self._reported_rate_limit = True
                logger.warning('Cronitor is rate limited for %.0f more seconds; dropping envelopes until then.', left)
            return
        try:
            response = self._send(url, gzip.compress(body, 6), request_headers(ingest_key), ingest_timeout())
        except Exception as e:
            self._report_send_failure('Cronitor could not send an envelope to %s: %s.', url, e)
            return
        status = getattr(response, 'status_code', None)
        if not isinstance(status, int):
            return
        if status == 429:
            delay = _retry_after(response)
            self._rate_limited_until = time.monotonic() + delay
            self._reported_rate_limit = False
            logger.warning('Cronitor rate limited the envelope (HTTP 429); not sending for %.0f seconds.', delay)
        elif status in (401, 403):
            if not self._reported_rejected_key:
                self._reported_rejected_key = True
                logger.error('Cronitor rejected the ingest key (HTTP %s). Check cronitor.ingest_key.', status)
        elif status >= 400:
            self._report_send_failure('Cronitor rejected an envelope with HTTP %s.', status)
        else:
            self._reported_send_failure = False

    def _report_send_failure(self, message, *args):
        """Log a failed send, unless one was logged since the last send that succeeded."""
        if not self._reported_send_failure:
            self._reported_send_failure = True
            logger.warning(message + ' Further failures are not logged until a send succeeds.', *args)

    def _http_send(self, url, data, headers, timeout):
        if self._session is None:
            from .monitor import retry_session
            self._session = retry_session(retries=SEND_RETRIES)
        return self._session.post(url, data=data, headers=headers, timeout=timeout)


_transport = Transport()
_atexit_registered = False
_finalizer_pid = None


def get_transport():
    return _transport


def set_transport(transport):
    """Replace the module transport (for tests or a custom ``send``). Returns the previous one."""
    global _transport
    previous, _transport = _transport, transport
    return previous


def configured():
    """True when an ingest key is set, valid or not."""
    return bool(cronitor.ingest_key)


def submit_event(event):
    return _transport.submit_event(event)


def submit_log(record):
    return _transport.submit_log(record)


def flush(timeout=2.0):
    """Block up to ``timeout`` seconds while queued events are sent."""
    try:
        return _transport.flush(timeout)
    except Exception as e:
        logger.warning('Cronitor flush failed: %s', e)
        return False


def _flush_at_exit():
    flush(ATEXIT_FLUSH_TIMEOUT)


def _register_atexit():
    global _atexit_registered, _finalizer_pid
    if not _atexit_registered:
        _atexit_registered = True
        atexit.register(_flush_at_exit)
    # a multiprocessing child can leave through os._exit, which skips atexit; the finalizers
    # registered in that child still run
    util = sys.modules.get('multiprocessing.util')
    if util is not None and _finalizer_pid != os.getpid():
        _finalizer_pid = os.getpid()
        util.Finalize(None, _flush_at_exit, exitpriority=0)
