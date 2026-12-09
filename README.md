# Cronitor Python Library
![Test](https://github.com/cronitorio/cronitor-python/workflows/Test/badge.svg)

[Cronitor](https://cronitor.io/) provides end-to-end monitoring for background jobs, websites, APIs, and anything else that can send or receive an HTTP request. This library provides convenient access to the Cronitor API from applications written in Python. See our [API docs](https://cronitor.io/docs/api) for detailed references on configuring monitors and sending telemetry pings.

In this guide:

- [Installation](#installation)
- [Monitoring Background Jobs](#monitoring-background-jobs)
- [Sending Telemetry Events](#sending-telemetry-events)
- [Error Tracking](#error-tracking)
- [Configuring Monitors](#configuring-monitors)
- [Package Configuration & Env Vars](#package-configuration)
- [Command Line Usage](#command-line-usage)

## Installation

```
pip install cronitor
```

## Monitoring Background Jobs

#### Celery Auto-Discover
`cronitor-python` can automatically discover all of your declared Celery tasks, including your Celerybeat scheduled tasks,
creating monitors for them and sending pings when tasks run, succeed, or fail. Your API keys can be found [here](https://cronitor.io/settings/api).

Requires Celery 4.0 or higher. Celery auto-discover utilizes the Celery [message protocol version 2](https://docs.celeryproject.org/en/stable/internals/protocol.html#version-2).

**Some important notes on support**

* Tasks on [solar schedules](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#solar-schedules) are not supported and will be ignored.
* [`django-celery-beat`](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#using-custom-scheduler-classes) is not yet supported, but is in the works.
* If you use the default `PersistentScheduler`, the celerybeat integration overrides the celerybeat local task run database (as referenced [here](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#starting-the-scheduler) in the docs), named `celerybeat-schedule` by default. If you currently specify a custom location for this database, this integration will override it. **Very** few people require setting custom locations for this database. If you fall into this group and want to use `cronitor-python`'s celerybeat integration, please reach out to Cronitor support.


```python
import cronitor.celery
from celery import Celery

app = Celery()
app.conf.beat_schedule = {
    'run-me-every-minute': {
        'task': 'tasks.every_minute_celery_task',
        'schedule': 60
    }
}

# Discover all of your celery tasks and automatically add monitoring.
cronitor.celery.initialize(app, api_key="apiKey123")

@app.task
def every_minute_celery_task():
    print("running a background job with celery...")

@app.task
def non_scheduled_celery_task():
    print("Even though I'm not on a schedule, I'll still be monitored!")
```

If you want only to monitor Celerybeat periodic tasks, and not tasks triggered any other way, you can set `celereybeat_only=True` when initializing:
```python
app = Celery()
cronitor.celery.initialize(app, api_key="apiKey123", celerybeat_only=True)
```

#### Manual Integration

The `@cronitor.job` is a lightweight way to monitor any background task regardless of how it is executed. It will send telemetry events before calling your function and after it exits. If your function raises an exception a `fail` event will be sent (and the exception re-raised).

```python
import cronitor

# your api keys can found here - https://cronitor.io/settings/api
cronitor.api_key = 'apiKey123'

# Apply the cronitor decorator to monitor any function.
# If no monitor matches the provided key, one will be created automatically.
@cronitor.job('send-invoices')
def send_invoices_task(*args, **kwargs):
    ...
```

#### You can provide monitor attributes that will be synced when your app starts

To sync attributes, provide an API key with monitor:write privileges.

```python
import cronitor

# Copy your SDK Integration key from https://cronitor.io/app/settings/api
cronitor.api_key = 'apiKey123'

@cronitor.job('send-invoices', attributes={'schedule': '0 8 * * *', 'notify': ['devops-alerts']})
def send_invoices_task(*args, **kwargs):
    ...
```

## Sending Telemetry Events

If you want to send a heartbeat events, or want finer control over when/how [telemetry events](https://cronitor.io/docs/telemetry-api) are sent for your jobs, you can create a monitor instance and call the `.ping` method.

```python
import cronitor

# your api keys can found here - https://cronitor.io/settings/api
cronitor.api_key = 'apiKey123'

# optionally, set an environment
cronitor.environment = 'staging'

monitor = cronitor.Monitor('heartbeat-monitor')
monitor.ping() # send a heartbeat event

# optional params can be passed as keyword arguements.
# for a complete list see https://cronitor.io/docs/telemetry-api#parameters
monitor.ping(
    state='run|complete|fail|ok', # run|complete|fail used to measure lifecycle of a job, ok used for manual reset only.
    message='', # message that will be displayed in alerts as well as monitor activity panel on your dashboard.
    metrics={
        'duration': 100, # how long the job ran (complete|fail only). cronitor will calculate this when not provided
        'count': 4500, # if your job is processing a number of items you can report a count
        'error_count': 10, # the number of errors that occurred while this job was running
        'queue_depth': 42,
        'quality_score': 0.87
    }
)
```

`metrics` accepts any metric name and value.

## Error Tracking

Cronitor captures exceptions and messages natively with no extra dependency and sends them from a background thread, so your application is never slowed down or interrupted by the network: requests time out after `cronitor.ingest_timeout` seconds (default 5), and nothing is ever raised to your code. A send that fails is logged as a warning once; later failures are not logged until a send succeeds.

Configure `cronitor.ingest_key` (or the `CRONITOR_INGEST_KEY` environment variable) using the ingest key from an Error App created in the Cronitor dashboard or via `cronitor.ErrorApp.create(...)`. `cronitor.ingest_url` is optional and defaults to `https://cronitor.link`. It is the host for both telemetry pings and error events, so setting it once moves both. EU accounts set it to `https://eu.cronitor.link`:

```python
import cronitor

cronitor.ingest_key = '<ingest_key>'                    # or CRONITOR_INGEST_KEY
# cronitor.ingest_url = 'https://eu.cronitor.link'     # EU accounts only, or CRONITOR_INGEST_URL
cronitor.environment = 'production'                    # optional, or CRONITOR_ENVIRONMENT
cronitor.release = '2.4.1'                             # optional, or CRONITOR_RELEASE
```

#### Capturing exceptions and messages

```python
try:
    import_orders()
except Exception as e:
    cronitor.capture_exception(
        e,
        monitor='import-orders',
        level='error',
        tags={'region': 'us-east-1'},
        extra={'batch': 42},
        fingerprint=['import-orders', 'timeout'],
    )

cronitor.capture_message(
    'Disk 90% full',
    level='warning',
    tags={'host': 'worker-1'},
    extra={'mount': '/var'},
    fingerprint='disk-space-warning',
)

# bound to a monitor and its environment
monitor = cronitor.Monitor('import-orders')
monitor.capture_exception()   # inside an except block, defaults to the current exception
monitor.capture_message('Import finished with warnings', level='warning')
```

`capture_exception` and `capture_message` return the event id, or `None` if nothing was sent (for example when `cronitor.ingest_key` is not configured). Events include the exception chain (`raise ... from ...`), the members of an exception group, stack frames with five lines of source context, the hostname, release, and environment. Local variables are never sent. `fingerprint` accepts a string or a list of strings for custom grouping; omit it to use Cronitor's default grouping.

Queued events are flushed automatically when the process exits. Call `cronitor.flush(timeout=2.0)` to flush earlier, for example at the end of a serverless handler.

Events are sent from a background thread. Under uWSGI, threads do not run unless you start it with `--enable-threads` (or `enable-threads = true`), so set that option or no event is sent.

#### Exceptions inside `@cronitor.job`

When a function decorated with `@cronitor.job` raises, the `fail` ping is sent first (best effort) and an unhandled exception event with the full stack trace follows, bound to the same monitor and run series.

Auto-capture defaults to `True`. Turn it off globally or per job:

```python
cronitor.capture_exceptions = False

@cronitor.job('import-orders', capture_exceptions=False)
def import_orders():
    ...
```

An exception is sent once: if your code already passed it to `capture_exception`, or an inner `@cronitor.job` captured it, it is not sent again when it leaves the job.

Exceptions and messages captured while a `@cronitor.job` runs are bound to that monitor and run automatically via a `ContextVar`. Threads started inside a job do not inherit this binding, so pass `monitor=` and `series=` explicitly to captures made from worker threads (`cronitor.capture.current_job()` returns the active binding).

#### Exceptions inside Celery tasks

With `cronitor.celery.initialize(app)`, a monitored task that fails sends an unhandled exception event bound to the task's monitor, with the task id as the run series. Errors a task lists in `throws` are expected and are not sent, and a retry sends nothing until the last attempt fails. Captures you make inside a task are bound to it in the same way. `cronitor.capture_exceptions = False` turns the automatic event off.

#### Managing Error Apps and Error Groups

Use `cronitor.ErrorApp` and `cronitor.ErrorGroup` with your REST API key (`cronitor.api_key`):

```python
import cronitor

cronitor.api_key = 'apiKey123'

# Create and manage Error Apps
app = cronitor.ErrorApp.create(name='Billing API')
print(app.key, app.ingest_key, app.ingest_url)

apps = cronitor.ErrorApp.list(page=1, pageSize=50)
app.update(name='Payments API')
app.rotate_key()  # refreshes app.ingest_key; the old key stops working immediately
app.delete()

# Query and triage Error Groups
groups = cronitor.ErrorGroup.list(app='app_0123456789abcdef', status='open', env='production')
group = cronitor.ErrorGroup('err_0123456789abcdef')
print(group.data.title)
group.update(status='resolved', env='production')

events = group.events(env='production', limit=25)
event = group.event(events['data'][0]['event_id'])
```

`ErrorApp.list` and `ErrorGroup.list` return one page (`page`, `pageSize`, default 50 rows). Pass `auto_paginate=True` to fetch every page. The API returns at most 200 rows in a page, so auto-pagination uses a page size of 200 when `pageSize` is larger.

## Logs

Log lines use the same `cronitor.ingest_key` as error tracking. Send the records of the standard `logging` module with a handler, or send one line directly:

```python
import logging
import cronitor

cronitor.ingest_key = '<ingest_key>'

logging.getLogger().addHandler(cronitor.LoggingHandler())   # INFO and above; pass level=logging.DEBUG for more
logging.getLogger('billing').warning('payment declined for order %s', 42)

cronitor.log('payment declined', level='warning', order_id=42)
```

Lines are sent in batches from a background thread and never block or raise. Each line carries the environment, the release, the hostname and a trace id. An exception captured in the same context carries the same trace id, so Cronitor shows the lines that led to an error. Lines logged inside `@cronitor.job` or a monitored Celery task also carry the monitor and the run, and each run has its own trace. Everything else in a process shares one trace; give a unit of work its own with `start_trace`:

```python
token = cronitor.start_trace()
try:
    handle(request)
finally:
    cronitor.end_trace(token)
```

## Configuring Monitors

### YAML Configuration File

You can configure all of your monitors using a single YAML file. This can be version controlled and synced to Cronitor as part of
a deployment or build process. For details on all of the attributes that can be set, see the [Monitor API](https://cronitor.io/docs/monitor-api) documentation.

```python
import cronitor

# your api keys can found here - https://cronitor.io/settings/api
cronitor.api_key = 'apiKey123'

cronitor.read_config('./cronitor.yaml') # parse the yaml file of monitors

cronitor.validate_config() # send monitors to Cronitor for configuration validation

cronitor.apply_config() # sync the monitors from the config file to Cronitor

cronitor.generate_config() # generate a new config file from the Cronitor API
```

The timeout value for validate_config, apply_config and generate_config is 10 seconds by default. The value can be rewritten by setting the environment variable `CRONITOR_TIMEOUT`. It can also be rewritten by assigning a value to cronitor.timeout.

```python
import cronitor

cronitor.timeout = 30
cronitor.apply_config()
```

The `cronitor.yaml` file supports four top level keys: `jobs`, `checks`, `heartbeats`, and `errors`. You can configure monitors under each key by defining [monitors](https://cronitor.io/docs/monitor-api#attributes). Monitors under `errors` have `type: 'error'`; their `error` object and `error.*` assertions are described in the [Errors API](https://cronitor.io/docs/errors-api#error-alerting-typeerror-monitors) documentation.

```yaml
jobs:
    nightly-database-backup:
        schedule: 0 0 * * *
        notify:
            - devops-alert-pagerduty
        assertions:
            - metric.duration < 5 minutes

    send-welcome-email:
        schedule: every 10 minutes
        assertions:
            - metric.count > 0
            - metric.duration < 30 seconds

checks:
    cronitor-homepage:
        request:
            url: https://cronitor.io
            regions:
                - us-east-1
                - eu-central-1
                - ap-northeast-1
        assertions:
            - response.code = 200
            - response.time < 2s

    cronitor-ping-api:
        request:
            url: https://cronitor.link/ping
        assertions:
            - response.body contains ok
            - response.time < .25s

heartbeats:
    production-deploy:
        notify:
            alerts: ['deploys-slack']
            events: true # send alert when the event occurs

errors:
    billing-errors:
        error: # which error events this monitor watches
            apps:
                - app_0123456789abcdef
            level: [error, fatal]
        assertions: # when it alerts
            - error.new = 0
            - error.group_count < 25 over 5 minutes
        notify:
            - devops-alert-pagerduty

```
#### Async Uploads
If you are working with large YAML files (300+ monitors), you may hit timeouts when trying to sync monitors in a single http request. This workload to be processed asynchronously by adding the key `async: true` to the config file. The request will immediately return a `batch_key`. If a `webhook_url` parameter is included, Cronitor will POST to that URL with the results of the background processing and will include the `batch_key` matching the one returned in the initial response.

### Monitor.put

You can also create and update monitors by calling `Monitor.put`. For details on all of the attributes that can be set see the Monitor API [documentation](https://cronitor.io/docs/monitor-api#attributes).

```python
import cronitor

monitors = cronitor.Monitor.put([
  {
    'type': 'job',
    'key': 'send-customer-invoices',
    'schedule': '0 0 * * *',
    'assertions': [
        'metric.duration < 5 min'
    ],
    'notify': ['devops-alerts-slack']
  },
  {
    'type': 'check',
    'key': 'Cronitor Homepage',
    'schedule': 'every 45 seconds',
    'request': {
        'url': 'https://cronitor.io'
    },
    'assertions': [
        'response.code = 200',
        'response.time < 600ms',
    ]
  },
  {
    'type': 'error',
    'key': 'new-billing-errors',
    'error': {'apps': ['app_0123456789abcdef']},
    'assertions': ['error.new = 0'],
    'notify': ['devops-alerts-slack']
  }
])
```

### Listing and Inspecting Monitors

You can fetch multiple monitors using `Monitor.list()` with optional filtering and pagination:

```python
import cronitor

# Fetch specific monitors by key
monitors = cronitor.Monitor.list(['backup-job', 'health-check', 'send-invoices'])

# Fetch all job monitors (first page, 100 results by default)
monitors = cronitor.Monitor.list()

# Fetch monitors with filters
monitors = cronitor.Monitor.list(type='check', state='failing')

# Fetch a specific page
monitors = cronitor.Monitor.list(type='job', page=2, pageSize=50)

# Fetch all pages automatically
monitors = cronitor.Monitor.list(type='job', auto_paginate=True)

# Search monitors
monitors = cronitor.Monitor.list(search='backup')
```

After fetching a monitor, access its data using the `.data` property. Nested data is automatically accessible via attributes:

```python
import cronitor

# Fetch an existing monitor
monitor = cronitor.Monitor('send-invoices')

# Access monitor attributes
print(monitor.data.name)
print(monitor.data.type)
print(monitor.data.schedule)

# Access nested data
print(monitor.data.attributes.code)
if monitor.data.latest_event:
    print(monitor.data.latest_event.stamp)
    print(monitor.data.latest_event.event)

# Pretty print the entire monitor as JSON
print(monitor.data)
```

### Pausing, Reseting, and Deleting

```python
import cronitor

monitor = cronitor.Monitor('heartbeat-monitor');

monitor.pause(24) # pause alerting for 24 hours
monitor.unpause() # alias for .pause(0)
monitor.ok() # manually reset to a passing state alias for monitor.ping({state: ok})
monitor.delete() # destroy the monitor
```

## Package Configuration

The package needs to be configured with your account's `API key` (for pings and the REST API), which is available on the [account settings](https://cronitor.io/settings) page. You can also optionally specify an `api_version` and an `environment`. If not provided, your account default is used. These can also be supplied using the environment variables `CRONITOR_API_KEY`, `CRONITOR_API_VERSION`, `CRONITOR_ENVIRONMENT`.

Additional settings:

- `cronitor.ingest_key` (`CRONITOR_INGEST_KEY`): Error App ingest key used to capture exceptions and messages.
- `cronitor.release` (`CRONITOR_RELEASE`): Release string attached to captured events.
- `cronitor.ingest_url` (`CRONITOR_INGEST_URL`): The one host that both telemetry pings and error events are sent to (default `https://cronitor.link`). EU accounts set it to `https://eu.cronitor.link`. A value without a scheme gets `https://`, and a path in the URL is kept. Pings go to `/p/<api_key>/<monitor>` and error envelopes to `/e` under this URL. The REST API (`https://cronitor.io/api`) is not affected.
- `cronitor.ingest_timeout` (`CRONITOR_INGEST_TIMEOUT`): Seconds allowed for each request to the ingest host, that is every telemetry ping and every error envelope (default `5`). A value that is not a positive number is ignored and 5 seconds is used.
- `cronitor.timeout` (`CRONITOR_TIMEOUT`): Seconds allowed for calls to the Cronitor REST API (default `10`). It does not apply to pings or error envelopes.
- `cronitor.capture_exceptions`: Module default for `@cronitor.job` auto-capture (default `True`).

```python
import cronitor

# your api keys can found here - https://cronitor.io/settings
cronitor.api_key = 'apiKey123'
cronitor.api_version = '2020-10-01'
cronitor.environment = 'cluster_1_prod'
cronitor.ingest_key = '<ingest_key>'
cronitor.release = '2.4.1'
```

## Command Line Usage

```bash
>> python -m cronitor -h

usage: cronitor [-h] [--apikey APIKEY] [--key KEY] [--msg MSG]
                (--run | --complete | --fail | --ok | --pause PAUSE)

Send status messages to Cronitor ping API.

optional arguments:
  -h, --help            show this help message and exit
  --authkey AUTHKEY, -a AUTHKEY
                        Auth Key from Account page
  --key KEY, -k KEY     Unique key for the monitor to take ping
  --msg MSG, -m MSG     Optional message to send with ping/fail
  --tick, -t            Call ping on given monitor
  --run, -r             Call ping with state=run on given monitor
  --complete, -C        Call ping with state=complete on given monitor
  --fail, -f            Call ping with state=fail on given monitor
  --pause PAUSE, -P PAUSE
                        Call pause on given monitor
```


## Contributing

Pull requests and features are happily considered! By participating in this project you agree to abide by the [Code of Conduct](http://contributor-covenant.org/version/2/0).

### To contribute

Fork, then clone the repo:

    git clone git@github.com:your-username/cronitor-python.git

Set up your machine:

    pip install -r requirements
    pip install pytest

Make sure the tests pass:

    pytest

**Optional:** Run integration tests against the real Cronitor API:

    export CRONITOR_TEST_API_KEY=your_api_key_here
    pytest cronitor/tests/test_integration.py -v

Make your change. Add tests for your change. Make the tests pass:

    pytest


Push to your fork and [submit a pull request]( https://github.com/cronitorio/cronitor-python/compare/)
