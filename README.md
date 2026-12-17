<p>
  <a href="https://monitor.io">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://cdn.cronitor.io/static/img/monitorio-logo-dark.svg">
      <source media="(prefers-color-scheme: light)" srcset="https://cdn.cronitor.io/static/img/monitorio-logo-light.svg">
      <img alt="Monitor.io" src="https://cdn.cronitor.io/static/img/monitorio-logo-light.svg" width="222" height="28">
    </picture>
  </a>
</p>

# Monitor.io Python SDK
![Test](https://github.com/monitor-io/monitorio-python/workflows/Test/badge.svg)

> Moved from `cronitorio/cronitor-python` ([`cronitor`](https://pypi.org/project/cronitor/) on PyPI).

[Monitor.io](https://monitor.io/) is production monitoring for developers and their agents — error tracking, cron and background job monitoring, uptime checks, heartbeats, web analytics, and status pages in one tool. Use the Python SDK to capture errors, monitor background jobs and scheduled tasks, send custom telemetry, and configure monitors via the API. See the [Monitor.io docs](https://monitor.io/docs) for full reference guides.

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
pip install monitorio-sdk
```

Requires Python 3.8 or newer.

## Monitoring Background Jobs

#### Celery Auto-Discover
`monitorio-sdk` can automatically discover all of your declared Celery tasks, including your Celerybeat scheduled tasks,
creating monitors for them and sending pings when tasks run, succeed, or fail. Your API keys can be found [here](https://monitor.io/settings/api).
With an ingest key alone (`monitorio.init(ingest_key=...)` and `monitorio.celery.initialize(app)`) tasks send their pings and errors; monitors for celerybeat tasks are created when beat starts with an API key.

Requires Celery 4.0 or higher. Celery auto-discover utilizes the Celery [message protocol version 2](https://docs.celeryproject.org/en/stable/internals/protocol.html#version-2).

**Some important notes on support**

* Tasks on [solar schedules](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#solar-schedules) are not supported and will be ignored.
* [`django-celery-beat`](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#using-custom-scheduler-classes) is not yet supported, but is in the works.
* If you use the default `PersistentScheduler`, the celerybeat integration overrides the celerybeat local task run database (as referenced [here](https://docs.celeryproject.org/en/stable/userguide/periodic-tasks.html#starting-the-scheduler) in the docs), named `celerybeat-schedule` by default. If you currently specify a custom location for this database, this integration will override it. **Very** few people require setting custom locations for this database. If you fall into this group and want to use `monitorio-sdk`'s celerybeat integration, please reach out to Monitor.io support.


```python
import monitorio.celery
from celery import Celery

app = Celery()
app.conf.beat_schedule = {
    'run-me-every-minute': {
        'task': 'tasks.every_minute_celery_task',
        'schedule': 60
    }
}

# Discover all of your celery tasks and automatically add monitoring.
monitorio.celery.initialize(app, api_key="apiKey123")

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
monitorio.celery.initialize(app, api_key="apiKey123", celerybeat_only=True)
```

#### Manual Integration

The `@monitorio.job` is a lightweight way to monitor any background task regardless of how it is executed. It will send telemetry events before calling your function and after it exits. If your function raises an exception a `fail` event will be sent (and the exception re-raised). The text of the exception is the message of that event, and what the function returns is the message of the `complete` event; credentials in either are replaced first (see Privacy).

```python
import monitorio

# your api keys can found here - https://monitor.io/settings/api
monitorio.api_key = 'apiKey123'

# Apply the monitorio decorator to monitor any function.
# If no monitor matches the provided key, one will be created automatically.
@monitorio.job('send-invoices')
def send_invoices_task(*args, **kwargs):
    ...
```

#### You can provide monitor attributes that will be synced when your app starts

To sync attributes, provide an API key with monitor:write privileges.

```python
import monitorio

# Copy your SDK Integration key from https://monitor.io/settings/api
monitorio.api_key = 'apiKey123'

@monitorio.job('send-invoices', attributes={'schedule': '0 8 * * *', 'notify': ['devops-alerts']})
def send_invoices_task(*args, **kwargs):
    ...
```

## Sending Telemetry Events

If you want to send a heartbeat events, or want finer control over when/how [telemetry events](https://monitor.io/docs/telemetry-api) are sent for your jobs, you can create a monitor instance and call the `.ping` method.

```python
import monitorio

# your api keys can found here - https://monitor.io/settings/api
monitorio.api_key = 'apiKey123'

# optionally, set an environment
monitorio.environment = 'staging'

monitor = monitorio.Monitor('heartbeat-monitor')
monitor.ping() # send a heartbeat event

# optional params can be passed as keyword arguements.
# for a complete list see https://monitor.io/docs/telemetry-api#parameters
monitor.ping(
    state='run|complete|fail|ok', # run|complete|fail used to measure lifecycle of a job, ok used for manual reset only.
    message='', # message that will be displayed in alerts as well as monitor activity panel on your dashboard.
    metrics={
        'duration': 100, # how long the job ran (complete|fail only). Monitor.io will calculate this when not provided
        'count': 4500, # if your job is processing a number of items you can report a count
        'error_count': 10, # the number of errors that occurred while this job was running
        'queue_depth': 42,
        'quality_score': 0.87
    }
)
```

`metrics` accepts any metric name and value.

## Error Tracking

Monitor.io captures exceptions and messages natively with no extra dependency and sends them from a background thread, so your application is never slowed down or interrupted by the network: requests time out after `monitorio.ingest_timeout` seconds (default 5), and nothing is ever raised to your code. A send that fails is logged as a warning once; later failures are not logged until a send succeeds. A redirect from the ingest host is never followed, so the ingest key and the event are only ever sent to the host you configured and, for Monitor.io's own hosts, its fallback hosts (see [Package Configuration](#package-configuration)); it counts as a failed send.

Configure `monitorio.ingest_key` (or the `MONITORIO_INGEST_KEY` environment variable) using the ingest key from an Error App created in the Monitor.io dashboard or via `monitorio.ErrorApp.create(...)`. `monitorio.ingest_url` is optional and defaults to `https://ingest.monitor.io`. It is the host for both telemetry pings and error events, so setting it once moves both. EU accounts set it to `https://eu.ingest.monitor.io` (`https://eu.cronitor.link` still works and is treated the same):

```python
import monitorio

monitorio.ingest_key = '<ingest_key>'                    # or MONITORIO_INGEST_KEY
# monitorio.ingest_url = 'https://eu.ingest.monitor.io' # EU accounts only, or MONITORIO_INGEST_URL
monitorio.environment = 'production'                    # optional, or MONITORIO_ENVIRONMENT
monitorio.release = '2.4.1'                             # optional, or MONITORIO_RELEASE
```

#### Automatic capture with `monitorio.init()`

`monitorio.init()` sets any of the options below and installs automatic capture. Call it once at startup, for Django in `settings.py`:

```python
import monitorio

monitorio.init(
    ingest_key='<ingest_key>',
    environment='production',
    release='2.4.1',
)
```

After `init()`:

- An exception that nothing catches, in the main thread or any other thread, is sent as unhandled (`sys.excepthook`, `threading.excepthook`).
- Log records at `ERROR` and above are sent as events with the logger name and the message template and arguments, and with the exception when the record has one (`logger.exception`). Records at `INFO` and above are kept as breadcrumbs. Change the thresholds with `log_event_level` and `log_breadcrumb_level` (`None` turns either off). Without `send_default_pii`, e-mail and IP addresses in this text are masked (see Privacy). The SDK's own `monitorio` loggers are ignored, and so is everything other libraries log while the SDK itself is on the network (`urllib3` logs the URL of a retried ping, which holds your API key).
- Outbound HTTP requests made with `http.client` (and so `requests`, `urllib3` and `urllib`) are kept as breadcrumbs with the method, URL without the query string, and status.
- When Django is importable, every request runs in its own scope and an exception that escapes a view is sent as unhandled with the request (URL, method, headers and the names of the query string parameters; with `send_default_pii=True` also their values and the form fields the view has already read) and the URL route as the transaction, for example `/orders/{order_id}/checkout`, including errors raised while a `StreamingHttpResponse` is sent, under WSGI and ASGI, from a sync or an async iterator (a `FileResponse` is left untouched, so the server can still send the file itself). SQL queries are kept as breadcrumbs, without their parameters and with every literal in the statement replaced (`WHERE email = ? AND age > ?`, see Privacy). Pass `django=False` to skip it.
- When Flask is importable, the same happens for every Flask app, with the endpoint name as the transaction (for example `checkout`) and, only with `send_default_pii=True`, the form or JSON body the app has already parsed. An app whose `wsgi_app` you wrapped in middleware such as `ProxyFix` is covered too, whether you wrapped it before or after `init()`. Flask older than 2.3 needs the `blinker` package; without it the Flask integration is not installed and a warning is logged.
- When Starlette or FastAPI is importable, every app runs in its own scope and an exception that escapes a route is sent as unhandled with the request and the route path as the transaction, for example `/orders/{order_id}`. With `send_default_pii=True` the JSON or form body the app read (up to 10 KB) is sent too; without it the body is not even copied.
- Celery tasks (with `monitorio.celery.initialize(app)`) each run in their own scope with the task name as the transaction.

The integrations are tested with Django 4.2 and newer, Flask 2.2 and newer, FastAPI 0.100 (Starlette 0.27) and newer, and Celery 5.3 and newer.

For any other WSGI or ASGI framework, wrap the app yourself:

```python
from monitorio.wsgi import MonitorioWSGIMiddleware
from monitorio.asgi import MonitorioASGIMiddleware

application = MonitorioWSGIMiddleware(application)  # WSGI
app = MonitorioASGIMiddleware(app)                  # ASGI (HTTP and websockets)
```

Each request then runs in its own scope, and an exception that escapes the app, including while a streamed WSGI response is iterated, is sent as unhandled with the request. The transaction is the request path with id-like segments replaced by `{id}`, for example `/orders/{id}/checkout`. Like Sentry's raw WSGI and ASGI middleware, these events never include cookies; the raw ASGI middleware also leaves out the client IP. The WSGI middleware never sends the request body; the ASGI middleware sends a JSON or form body the app read only with `send_default_pii=True`.

The last 100 breadcrumbs (`max_breadcrumbs`) are attached to each event. `monitorio.init(integrations=False)` sets options without installing anything. Settings you assign directly, such as `monitorio.ingest_key = ...`, keep working.

#### User, tags, extra and context

```python
monitorio.set_user({'id': '42', 'email': 'ada@example.com'})
monitorio.set_tag('tenant', 'acme')
monitorio.set_extra('batch', 42)
monitorio.set_context('order', {'id': 'ord_7', 'total': 49})
monitorio.add_breadcrumb(message='cache warmed', category='cache')
```

These apply to every later event from the same scope. Set in the main thread, they apply process-wide; each other thread starts with a copy of that scope, and inside a Django request they last for that request only; use `with monitorio.scope.isolated():` to get the same isolation around other units of work. Tags and extra passed to `capture_exception` or `capture_message` win over the scope's. After `monitorio.init()`, every event also carries `runtime` and `os` contexts.

#### Filtering and sampling

```python
def before_send(event, hint):
    if event.get('logger') == 'noisy.module':
        return None          # drop it
    return event             # or a changed copy

monitorio.init(
    ingest_key='<ingest_key>',
    before_send=before_send,               # hint['exc_info'] holds the exception, when there is one
    ignore_errors=[KeyboardInterrupt, 'myapp.errors.Expected'],   # classes, or class names
    sample_rate=0.5,                       # send half of the events
)
```

`sample_rate` is a number from 0 to 1; a string that holds one, as read from an environment variable, is accepted. Any other value is ignored with a warning and every event is sent.

If `before_send` raises, the event is dropped and a warning is logged: a scrubbing hook that fails never lets the unscrubbed event out.

#### Privacy

By default no user, cookies, client IP addresses, request bodies or query string values are collected automatically: the request body is left out, every query string parameter keeps its name and loses its value (`?email=[Filtered]&page=[Filtered]`; a parameter without a value, `?flag`, stays as it is), `X-Forwarded-For` and similar headers are filtered, and the access logs of uvicorn, gunicorn, hypercorn, aiohttp, tornado and the werkzeug development server, whose lines start with the client address, are not kept as breadcrumbs. Set `send_default_pii=True` to add the logged-in user (Django's `request.user`, Flask-Login's `current_user`, or Starlette's `request.user`), the client IP, cookies, the values of the query string, the request body (Django form fields, the Flask form or JSON body, a Starlette, FastAPI or ASGI JSON or form body, each only as far as the app has read it), access-log breadcrumbs, and e-mail and IP addresses in log text. `Authorization`, `Cookie` and API key headers, and query string parameters, form fields, cookies and local variables whose names look sensitive are always replaced with `[Filtered]`, also with `send_default_pii=True` (`?token=[Filtered]&page=2`), and so is any local variable whose value looks like a payment card number. The request URL and the `Host` header are sent without userinfo (`user:password@`), and neither the URL nor the query string carries a fragment. A header whose value is a URL or holds one, such as `Referer`, `Origin`, `X-Original-Url` or `Link`, is filtered in the same way whatever its name: no userinfo, no fragment, and the query string treated like the request's. A user you set with `monitorio.set_user()` is always sent. `monitorio.api_key`, `monitorio.ingest_key` and an API key you gave to a monitor (`monitorio.Monitor('key', api_key=...)`; the newest 100 are remembered) are replaced with `[Filtered]` wherever they appear in an event, for example inside a URL in a breadcrumb, a log message or the text of an exception from a failed ping.

Credentials inside free text are replaced before an event is sent: in exception messages, in the text of `capture_message`, in breadcrumb messages, and in the message, template and parameters of an event made from a log record. Three shapes are recognized: `Bearer <token>` and `Basic <token>`, the userinfo of a URL (`postgres://user:password@db/app` is sent as `postgres://[Filtered]@db/app`), and `name=value` or `name: value` where the name looks sensitive (`token=[Filtered]`). Everything else in an exception message, in the text of `capture_message` and in a breadcrumb you add yourself is sent as written, e-mail and IP addresses included, so do not put personal data there that you do not want in Monitor.io.

Text that comes from your application's log is treated more strictly, because a log line is written for the people who run the application and often names who did what from where. Without `send_default_pii`, e-mail addresses and IPv4 and IPv6 addresses are replaced with `[Filtered]` in breadcrumbs made from log records and in the message, template and parameters of an event made from a log record (`sign-in of [Filtered] from [Filtered]`). The exception attached to `logger.exception(...)` keeps its own message. With `send_default_pii=True` nothing is masked.

An SQL statement in a breadcrumb never carries a value, with or without `send_default_pii`: the parameters of a query are not collected, and the string and numeric literals written into the statement are replaced with `?` (`SELECT * FROM users WHERE email = ? LIMIT ?`). Names, keywords, placeholders and comments stay. The statement is read the way the database of the connection reads it (in MySQL a string can stand in double quotes, in PostgreSQL between `$$`). Where the text can be read in two ways, such as a quote after a backslash, or a literal does not end, for example because the statement was cut at 1000 characters, the rest of the statement is replaced as well. This applies to the breadcrumbs of the Django integration and to a breadcrumb you add with `type='query'` (name the database in `data={'db.system': 'mysql'}` when it is MySQL, PostgreSQL or Oracle).

The `message` of a ping is treated like the text of an event. `@monitorio.job` sends the text of the exception with the `fail` ping when your function raises, and what your function returned with the `complete` ping (pass `include_output=False` to send no return value). The Celery integration sends the text of the exception of a failed or retried task. In these messages, and in one you pass yourself to `monitor.ping(message=...)`, credentials in the three shapes above are replaced (`token=[Filtered]`). Everything else, e-mail and IP addresses included, is sent as written.

A name looks sensitive when it holds one of these words anywhere: password, passwd, pwd, secret, token, api_key, apikey, auth, credential, session, csrf, xsrf, cookie, private_key, access_key, jwt, bearer, signature, dsn, card, cvv, cvc, iban, ssn. `otp` and `pin` count as a whole part of a name (`otp`, `otp_code`, `user-pin`, `userPin`, but not `shipping`), and `code`, the one-time code of an OAuth or sign-in redirect, only as the whole name (`?code=...`, but not `status_code`). The names are compared without regard to case.

Local variables are never sent unless you turn them on with `monitorio.init(include_local_variables=True)` (or `monitorio.include_local_variables = True`). Each frame then carries up to 50 variables, each cut to 256 characters. Plain data (numbers, strings, bytes, `None`, dates, decimals, and lists, tuples, sets and dicts of them, shortened to 10 items and 3 levels) is written like its `repr`. Any other object is written as its type only, for example `<myapp.models.Order>` or `<django.db.models.query.QuerySet>`: its `repr()` is never called and it is never iterated, so capturing an error cannot run a database query or any other code of the object. What the request data filters is filtered in variables too: the WSGI `environ`, the ASGI `scope` and the request objects of the web frameworks are replaced by a marker such as `<WSGI environ>` and never serialized; values under sensitive keys are filtered at any depth of a dict or a list of header pairs; `Bearer ...` credentials and sensitive `name=value` or `"name": "value"` pairs are filtered inside strings and raw bodies; and client address keys such as `REMOTE_ADDR` and `X-Forwarded-For` are filtered unless `send_default_pii` is set.

Without `monitorio.init()`, `capture_exception` and `capture_message` send the event that version 4.10.0 sent, with the same fields: no local variables, no `runtime` and `os` contexts, and nothing is captured automatically. The only difference is that credentials in the exception message or the message text are replaced, as described above.

#### Capturing exceptions and messages

```python
try:
    import_orders()
except Exception as e:
    monitorio.capture_exception(
        e,
        monitor='import-orders',
        level='error',
        tags={'region': 'us-east-1'},
        extra={'batch': 42},
        fingerprint=['import-orders', 'timeout'],
    )

monitorio.capture_message(
    'Disk 90% full',
    level='warning',
    tags={'host': 'worker-1'},
    extra={'mount': '/var'},
    fingerprint='disk-space-warning',
)

# bound to a monitor and its environment
monitor = monitorio.Monitor('import-orders')
monitor.capture_exception()   # inside an except block, defaults to the current exception
monitor.capture_message('Import finished with warnings', level='warning')
```

`capture_exception` and `capture_message` return the event id, or `None` if nothing was sent (for example when `monitorio.ingest_key` is not configured). Events include the exception chain (`raise ... from ...`), the members of an exception group, stack frames with five lines of source context, the hostname, release, and environment. Source context is only read from Python source: a regular file named `*.py` or `*.pyw`, or the script Python was started with, of at most 5 MB. A frame of code that was compiled under another file name, a template or a configuration file run with `exec` for example, is sent without source lines. Local variables are left out unless you set `include_local_variables=True` (see Privacy). `fingerprint` accepts a string or a list of strings for custom grouping; omit it to use Monitor.io's default grouping.

An event is at most 200 KB of JSON, the size Monitor.io's ingest accepts whole. A larger one is trimmed until it fits, in this order: local variables, the source lines around each frame, `extra`, breadcrumbs, the request body, and then the oldest frames of each exception (the last 20 are kept, then 10, 5, 2, 1). `extra['_trimmed']` on the event says what was dropped.

Queued events are flushed automatically when the process exits. Call `monitorio.flush(timeout=2.0)` to flush earlier, for example at the end of a serverless handler.

Events are sent from a background thread. Under uWSGI, threads do not run unless you start it with `--enable-threads` (or `enable-threads = true`), so set that option or no event is sent.

#### Exceptions inside `@monitorio.job`

When a function decorated with `@monitorio.job` raises, the `fail` ping is sent first (best effort) and an unhandled exception event with the full stack trace follows, bound to the same monitor and run series.

Auto-capture defaults to `True`. Turn it off globally or per job:

```python
monitorio.capture_exceptions = False

@monitorio.job('import-orders', capture_exceptions=False)
def import_orders():
    ...
```

An exception is sent once: if your code already passed it to `capture_exception`, an inner `@monitorio.job` captured it, or a log record or integration sent it, it is not sent again.

Exceptions and messages captured while a `@monitorio.job` runs are bound to that monitor and run automatically via a `ContextVar`. Threads started inside a job do not inherit this binding, so pass `monitor=` and `series=` explicitly to captures made from worker threads (`monitorio.capture.current_job()` returns the active binding).

#### Exceptions inside Celery tasks

With `monitorio.celery.initialize(app)`, a monitored task that fails sends an unhandled exception event bound to the task's monitor, with the task id as the run series. Errors a task lists in `throws` are expected and are not sent, and a retry sends nothing until the last attempt fails. Captures you make inside a task are bound to it in the same way. `monitorio.capture_exceptions = False` turns the automatic event off.

#### Managing Error Apps and Error Groups

Use `monitorio.ErrorApp` and `monitorio.ErrorGroup` with your REST API key (`monitorio.api_key`):

```python
import monitorio

monitorio.api_key = 'apiKey123'

# Create and manage Error Apps
app = monitorio.ErrorApp.create(name='Billing API')
print(app.key, app.ingest_key, app.ingest_url)

apps = monitorio.ErrorApp.list(page=1, pageSize=50)
app.update(name='Payments API')
app.rotate_key()  # refreshes app.ingest_key; the old key stops working immediately
app.delete()

# Query and triage Error Groups
groups = monitorio.ErrorGroup.list(app='app_0123456789abcdef', status='open', env='production')
group = monitorio.ErrorGroup('err_0123456789abcdef')
print(group.data.title)
group.update(status='resolved', env='production')

events = group.events(env='production', limit=25)
event = group.event(events['data'][0]['event_id'])
```

`ErrorApp.list` and `ErrorGroup.list` return one page (`page`, `pageSize`, default 50 rows). Pass `auto_paginate=True` to fetch every page. The API returns at most 200 rows in a page, so auto-pagination uses a page size of 200 when `pageSize` is larger.

## MCP Servers

See which tools your MCP server's users call, how fast each one answers, and how it fails. Calls are sent with the same ingest key as errors.

Wrap an ASGI app, such as one built with the official `mcp` package:

```python
import monitorio

monitorio.init(ingest_key='your_ingest_key')

app = monitorio.mcp.ASGIMiddleware(app, server='acme', path='/mcp')
```

Or decorate a Django view:

```python
@monitorio.mcp.django_view(server='acme', account=lambda request: request.user.pk)
def mcp(request):
    ...
```

`account` is optional. It returns your own ID for the account that made the request, and is called after your handler has run. `ASGIMiddleware` takes it too, and passes it the ASGI scope.

Tool arguments and results are never sent, only their sizes. Each tool call is sent with its name, duration, outcome, account and client. Other requests, such as tool lists and rejected sign-ins, are sent as counts.

## Configuring Monitors

### YAML Configuration File

You can configure all of your monitors using a single YAML file. This can be version controlled and synced to Monitor.io as part of
a deployment or build process. For details on all of the attributes that can be set, see the [Monitor API](https://monitor.io/docs/monitor-api) documentation.

```python
import monitorio

# your api keys can found here - https://monitor.io/settings/api
monitorio.api_key = 'apiKey123'

monitorio.read_config('./monitorio.yaml') # parse the yaml file of monitors

monitorio.validate_config() # send monitors to Monitor.io for configuration validation

monitorio.apply_config() # sync the monitors from the config file to Monitor.io

monitorio.generate_config() # generate a new config file from the Monitor.io API
```

The timeout value for validate_config, apply_config and generate_config is 10 seconds by default. The value can be rewritten by setting the environment variable `MONITORIO_TIMEOUT`. It can also be rewritten by assigning a value to monitorio.timeout.

```python
import monitorio

monitorio.timeout = 30
monitorio.apply_config()
```

The `monitorio.yaml` file (falling back to `cronitor.yaml` if present) supports four top level keys: `jobs`, `checks`, `heartbeats`, and `errors`. You can configure monitors under each key by defining [monitors](https://monitor.io/docs/monitor-api#attributes). Monitors under `errors` have `type: 'error'`; their `error` object and `error.*` assertions are described in the [Errors API](https://monitor.io/docs/errors-api#error-alerting-typeerror-monitors) documentation.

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
    monitorio-homepage:
        request:
            url: https://monitor.io
            regions:
                - us-east-1
                - eu-central-1
                - ap-northeast-1
        assertions:
            - response.code = 200
            - response.time < 2s

    monitorio-ping-api:
        request:
            url: https://ingest.monitor.io/ping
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
If you are working with large YAML files (300+ monitors), you may hit timeouts when trying to sync monitors in a single http request. This workload to be processed asynchronously by adding the key `async: true` to the config file. The request will immediately return a `batch_key`. If a `webhook_url` parameter is included, Monitor.io will POST to that URL with the results of the background processing and will include the `batch_key` matching the one returned in the initial response.

### Monitor.put

You can also create and update monitors by calling `Monitor.put`. For details on all of the attributes that can be set see the Monitor API [documentation](https://monitor.io/docs/monitor-api#attributes).

```python
import monitorio

monitors = monitorio.Monitor.put([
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
    'key': 'Monitor.io Homepage',
    'schedule': 'every 45 seconds',
    'request': {
        'url': 'https://monitor.io'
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
import monitorio

# Fetch specific monitors by key
monitors = monitorio.Monitor.list(['backup-job', 'health-check', 'send-invoices'])

# Fetch all job monitors (first page, 100 results by default)
monitors = monitorio.Monitor.list()

# Fetch monitors with filters
monitors = monitorio.Monitor.list(type='check', state='failing')

# Fetch a specific page
monitors = monitorio.Monitor.list(type='job', page=2, pageSize=50)

# Fetch all pages automatically
monitors = monitorio.Monitor.list(type='job', auto_paginate=True)

# Search monitors
monitors = monitorio.Monitor.list(search='backup')
```

After fetching a monitor, access its data using the `.data` property. Nested data is automatically accessible via attributes:

```python
import monitorio

# Fetch an existing monitor
monitor = monitorio.Monitor('send-invoices')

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
import monitorio

monitor = monitorio.Monitor('heartbeat-monitor');

monitor.pause(24) # pause alerting for 24 hours
monitor.unpause() # alias for .pause(0)
monitor.ok() # manually reset to a passing state alias for monitor.ping({state: ok})
monitor.delete() # destroy the monitor
```

## Package Configuration

The package needs to be configured with your account's `API key` (for pings, monitor sync and the REST API), which is available on the [account settings](https://monitor.io/settings) page, or with an Error App's `ingest key` (for errors and pings). You can also optionally specify an `api_version` and an `environment`. If not provided, your account default is used. These can also be supplied using the environment variables `MONITORIO_API_KEY`, `MONITORIO_API_VERSION`, `MONITORIO_ENVIRONMENT` (legacy `CRONITOR_*` environment variables are also supported as fallbacks, with `MONITORIO_*` taking precedence).

Additional settings:

- `monitorio.ingest_key` (`MONITORIO_INGEST_KEY`): Error App ingest key used to capture exceptions and messages, and to send pings when no API key is set.
- `monitorio.release` (`MONITORIO_RELEASE`): Release string attached to captured events.
- `monitorio.ingest_url` (`MONITORIO_INGEST_URL`): The host that both telemetry pings and error events are sent to (default `https://ingest.monitor.io`). EU accounts set it to `https://eu.ingest.monitor.io`; `https://eu.cronitor.link` still works and is treated the same. A value without a scheme gets `https://`, and a path in the URL is kept. Pings go to `/p/<key>/<monitor>` and error envelopes to `/e` under this URL. The REST API (`https://monitor.io/api`) is not affected.
- `monitorio.ingest_timeout` (`MONITORIO_INGEST_TIMEOUT`): Seconds allowed for each request to the ingest host, that is every telemetry ping and every error envelope (default `5`). A value that is not a positive number is ignored and 5 seconds is used.
- `monitorio.timeout` (`MONITORIO_TIMEOUT`): Seconds allowed for calls to the Monitor.io REST API (default `10`). It does not apply to pings or error envelopes.
- `monitorio.capture_exceptions`: Module default for `@monitorio.job` auto-capture (default `True`).

```python
import monitorio

# your api keys can found here - https://monitor.io/settings
monitorio.api_key = 'apiKey123'
monitorio.api_version = '2020-10-01'
monitorio.environment = 'cluster_1_prod'
monitorio.ingest_key = '<ingest_key>'
monitorio.release = '2.4.1'
```

An ingest key alone sends both errors and job pings: a ping is sent with the API key when one is set, and with the ingest key otherwise. Monitor sync (the `attributes` of `@monitorio.job`, celerybeat monitors, YAML config) and the REST API need an API key.

A ping or an error event that gets no HTTP response (a DNS, connection or TLS failure, or a timeout) is sent to the next of Monitor.io's hosts at once, and to each host once: first `https://ingest.monitor.io`, then `https://cronitor.link`, then `https://monitor.io`. With an EU `ingest_url` it is `https://eu.ingest.monitor.io`, then `https://eu.cronitor.link`, and never a US host. After a fallback host answers, requests start at that host for 5 minutes. Any other `ingest_url`, such as a proxy, is the only host tried.

## Command Line Usage

```bash
>> python -m monitorio -h

usage: monitorio [-h] [--apikey APIKEY] [--key KEY] [--msg MSG]
                (--run | --complete | --fail | --ok | --pause PAUSE)

Send status messages to Monitor.io ping API.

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

    git clone git@github.com:your-username/monitorio-python.git

Set up your machine:

    pip install -r requirements.txt -r requirements-dev.txt
    pip install -r requirements-frameworks.txt   # optional: Django, Flask, FastAPI and Celery, for the integration tests

Make sure the tests pass:

    pytest

The default run never leaves your machine: `conftest.py` fails any test that connects to a host other than loopback, and tests that need an HTTP server start one on `127.0.0.1`.

**Optional:** Run the tests marked `live` against the real Monitor.io API. Without the variable they are skipped, and the summary says so:

    export MONITORIO_TEST_API_KEY=your_api_key_here
    pytest monitorio/tests/test_integration.py -v

Make your change. Add tests for your change. Make the tests pass:

    pytest


Push to your fork and [submit a pull request]( https://github.com/monitor-io/monitorio-python/compare/)
