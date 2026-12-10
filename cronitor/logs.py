"""Log lines.

``cronitor.log`` sends one line. ``cronitor.LoggingHandler`` sends the records of the standard
``logging`` module. Lines are batched on the ingest thread and carry the trace id of their context
(``capture.current_trace_id``), so Cronitor can show the lines that led to an error. Inside
``@cronitor.job`` they also carry the monitor and the run.
"""
import logging
import time

import cronitor
from . import capture, ingest

_log = logging.getLogger(__name__)

MAX_BODY_LENGTH = 8000
MAX_ATTRIBUTES = 50
MAX_ATTRIBUTE_KEY_LENGTH = 64
MAX_ATTRIBUTE_VALUE_LENGTH = 1000

# name on the wire and OpenTelemetry severity number
LEVELS = {
    'debug': ('debug', 5), 'info': ('info', 9), 'warning': ('warn', 13), 'warn': ('warn', 13),
    'error': ('error', 17), 'critical': ('fatal', 21), 'fatal': ('fatal', 21),
}
# loggers whose records are written while a line is being sent; forwarding them would never end
OWN_LOGGERS = ('cronitor', 'urllib3', 'requests')


def log(message, level='info', **attributes):
    """Send one log line. Returns False when it was not queued."""
    try:
        return ingest.submit_log(_record(message, level, attributes))
    except Exception as e:
        _log.warning('Cronitor could not capture a log line: %s', e)
        return False


class LoggingHandler(logging.Handler):
    """Sends ``logging`` records to Cronitor: ``logging.getLogger().addHandler(cronitor.LoggingHandler())``."""

    def __init__(self, level=logging.INFO):
        logging.Handler.__init__(self, level)

    def emit(self, record):
        try:
            if record.name.split('.')[0] in OWN_LOGGERS:
                return
            attributes = {'logger.name': record.name}
            if record.exc_info and record.exc_info[0] is not None:
                attributes['exception.type'] = record.exc_info[0].__name__
            ingest.submit_log(_record(record.getMessage(), record.levelname, attributes, record.created))
        except Exception:
            self.handleError(record)


def _record(message, level, attributes, timestamp=None):
    name, severity = LEVELS.get(capture._safe_str(level).lower(), LEVELS['info'])
    monitor, series, env = capture._binding(None, None, None)
    bound = {'sentry.environment': env, 'sentry.release': cronitor.release, 'server.address': capture._hostname(),
             capture.MONITOR_TAG: monitor, capture.SERIES_TAG: series}
    typed = {}
    for key, value in list(bound.items()) + list(attributes.items()):
        if value is None or len(typed) >= MAX_ATTRIBUTES:
            continue
        key = capture._truncate(capture._safe_str(key), MAX_ATTRIBUTE_KEY_LENGTH)
        if key not in typed:
            typed[key] = _typed(value)
    return {
        'timestamp': float(timestamp if timestamp is not None else time.time()),
        'trace_id': capture.current_trace_id(),
        'level': name,
        'severity_number': severity,
        'body': capture._truncate(capture._safe_str(message), MAX_BODY_LENGTH),
        'attributes': typed,
    }


def _typed(value):
    if isinstance(value, bool):
        return {'value': value, 'type': 'boolean'}
    if isinstance(value, int):
        return {'value': value, 'type': 'integer'}
    if isinstance(value, float):
        return {'value': value, 'type': 'double'}
    return {'value': capture._truncate(capture._safe_str(value), MAX_ATTRIBUTE_VALUE_LENGTH), 'type': 'string'}
