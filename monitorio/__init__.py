import logging
import os
from datetime import datetime
from functools import wraps
import sys
import yaml
from yaml.loader import SafeLoader
import time
import atexit
import threading

from .monitor import Monitor, YAML
from .errors import ErrorApp, ErrorGroup
from . import capture, ingest
from .ingest import flush
from .capture import capture_exception, capture_message
from . import mcp
from .scope import set_user, set_tag, set_extra, set_context, add_breadcrumb

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

def _getenv(name, default=None):
    return os.getenv('MONITORIO_' + name) or os.getenv('CRONITOR_' + name) or default


# configuration variables
api_key = _getenv('API_KEY')
api_version = _getenv('API_VERSION')
environment = _getenv('ENVIRONMENT')
config = _getenv('CONFIG')
timeout = _getenv('TIMEOUT')
if timeout is not None:
    timeout = int(timeout)

ingest_key = _getenv('INGEST_KEY')
ingest_url = _getenv('INGEST_URL') or ingest.DEFAULT_INGEST_URL
ingest_timeout = ingest.timeout_seconds(_getenv('INGEST_TIMEOUT'))
release = _getenv('RELEASE')
capture_exceptions = True
send_default_pii = False
include_local_variables = False
before_send = None
ignore_errors = []
sample_rate = 1.0
max_breadcrumbs = 100
log_event_level = logging.ERROR
log_breadcrumb_level = logging.INFO

INIT_OPTIONS = ('api_key', 'ingest_key', 'ingest_url', 'ingest_timeout', 'environment', 'release',
                'capture_exceptions', 'send_default_pii', 'include_local_variables', 'before_send',
                'ignore_errors', 'sample_rate', 'max_breadcrumbs', 'log_event_level', 'log_breadcrumb_level')

celerybeat_only = False

# set by init(). Until then events carry exactly what 4.10.0 sent.
_initialized = False

# monitor attributes can be synced at process startup
monitor_attributes = []

# this is a pointer to the module object instance itself.
this = sys.modules[__name__]

def init(integrations=True, django=None, **options):
    """Set any of INIT_OPTIONS and install automatic capture.

    With ``integrations`` (the default) uncaught exceptions in any thread and ERROR log
    records are sent, and INFO log records and outbound HTTP requests become breadcrumbs.
    The Django integration is installed when Django is importable, or when ``django=True``.

    Events sent after ``init()`` also carry the ``runtime`` and ``os`` contexts. Local variables
    are only sent with ``include_local_variables=True``.
    """
    unknown = set(options) - set(INIT_OPTIONS)
    if unknown:
        raise TypeError('Unknown monitorio.init() option(s): %s' % ', '.join(sorted(unknown)))
    if options.get('sample_rate') is not None:
        rate = capture.as_sample_rate(options['sample_rate'])
        if rate is None:
            logger.warning('monitorio.init() ignored sample_rate=%r: it must be a number from 0 to 1.',
                           options.pop('sample_rate'))
        else:
            options['sample_rate'] = rate
    for name, value in options.items():
        setattr(this, name, value)
    this._initialized = True
    if integrations:
        from . import integrations as automatic
        automatic.install(django=django)


class MonitorNotFound(Exception):
    pass

class ErrorAppNotFound(Exception):
    pass

class ErrorGroupNotFound(Exception):
    pass

class ConfigValidationError(Exception):
    pass

class APIValidationError(Exception):
    pass

class AuthenticationError(Exception):
    pass

class APIError(Exception):
    pass

class State(object):
    OK = 'ok'
    RUN = 'run'
    COMPLETE = 'complete'
    FAIL = 'fail'

def _safe_ping(monitor, **params):
    """Pings are best effort: a telemetry outage must never stop or fail the job."""
    try:
        return monitor.ping(**params)
    except Exception as e:
        # the exception text of a failed request holds the ping URL, and so the API key
        logger.warning('Monitor.io could not send the %s ping for %s: %s',
                       params.get('state'), monitor.key, type(e).__name__)
        return None


def job(key, env=None, log_output=True, include_output=True, attributes=None, capture_exceptions=None):

    if type(attributes) is dict:
        attributes['key'] = key
        monitor_attributes.append(attributes)

    def wrapper(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            start = datetime.now().timestamp()

            monitor = Monitor(key, env=env)
            # use start as the series param to match run/fail/complete correctly
            _safe_ping(monitor, state=State.RUN, series=start)
            job_env = env or this.environment
            token = capture.bind_job(key, start, job_env)
            try:
                out = func(*args, **kwargs)
            except Exception as e:
                duration = datetime.now().timestamp() - start
                _safe_ping(monitor, state=State.FAIL, message=str(e), metrics={'duration': duration}, series=start)
                should_capture = this.capture_exceptions if capture_exceptions is None else capture_exceptions
                if should_capture:
                    capture.capture_unhandled(e, monitor=key, series=start, env=job_env, mechanism='monitorio.job')
                raise e
            finally:
                capture.unbind_job(token)

            duration = datetime.now().timestamp() - start
            message = str(out) if all([log_output, include_output]) else None
            _safe_ping(monitor, state=State.COMPLETE, message=message, metrics={'duration': duration}, series=start)
            return out

        return wrapped
    return wrapper

DEFAULT_CONFIG_FILES = ('./monitorio.yaml', './cronitor.yaml')


def _default_config_path():
    for candidate in DEFAULT_CONFIG_FILES:
        if os.path.exists(candidate):
            return candidate
    return None


def generate_config():
    config = this.config or './monitorio.yaml'
    with open(config, 'w') as conf:
        conf.writelines(Monitor.as_yaml())

def validate_config():
    return apply_config(rollback=True)

def apply_config(rollback=False):
    resolved = this.config or _default_config_path()
    if not resolved:
        raise ConfigValidationError("Must set a path to config file e.g. monitorio.config = './monitorio.yaml'")
    this.config = resolved

    config = read_config(output=True)
    try:
        monitors = Monitor.put(monitors=config, rollback=rollback, format=YAML)
        job_count = len(monitors.get('jobs', []))
        check_count = len(monitors.get('checks', []))
        heartbeat_count = len(monitors.get('heartbeats', []))
        error_count = len(monitors.get('errors', []))
        total_count = sum([job_count, check_count, heartbeat_count, error_count])
        logger.info('{} monitor{} {}'.format(total_count, 's' if total_count != 1 else '', 'validated.' if rollback else 'synced.',))
        return True
    except (yaml.YAMLError, ConfigValidationError, APIValidationError, APIError, AuthenticationError) as e:
        logger.error(e)
        return False

def read_config(path=None, output=False):
    resolved = path or this.config or _default_config_path()
    if not resolved:
        raise ConfigValidationError("Must include a path to config file e.g. monitorio.read_config('./monitorio.yaml')")
    this.config = resolved

    with open(this.config, 'r') as conf:
        data = yaml.load(conf, Loader=SafeLoader)
        if output:
            return data

if this.config:
    this.read_config() # set config vars contained within

def sync_monitors(wait=1):
    global monitor_attributes
    if wait > 0:
        time.sleep(wait)

    if len(monitor_attributes):
        Monitor.put(monitor_attributes)
        monitor_attributes = []

try:
    sync
except NameError:
    sync = threading.Thread(target=sync_monitors)
    sync.start()
    atexit.register(sync.join)
