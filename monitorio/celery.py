import typing
import datetime
import humanize
import logging
from monitorio import State, Monitor, capture, scope
import monitorio
import functools
import shutil
import tempfile
import sys

logger = logging.getLogger(__name__)
try:
    import celery
    import celery.beat
    from celery.schedules import crontab, schedule, solar
    from celery.signals import beat_init, task_prerun, task_postrun, task_failure, task_success, task_retry

    if typing.TYPE_CHECKING:
        from typing import Dict, List, Union, Optional, Tuple
        import billiard.einfo
        from celery.worker.request import Request
except ImportError:
    logger.error("Cannot use the monitorio.celery module without celery installed")
    sys.exit(1)

# For the signals to properly register, they need to be top-level objects.
# Since they are defined dynamically in initialize(), we have to declare them up top,
# make them global, and override them.
celerybeat_startup = None
ping_monitor_before_task = None
ping_monitor_on_success = None
ping_monitor_on_failure = None
ping_monitor_on_retry = None
unbind_after_task = None

# where a task's request keeps the token of its capture binding
BINDING_ATTRIBUTE = 'monitorio_capture_binding'
# where a task's request keeps the token of its own scope
SCOPE_ATTRIBUTE = 'monitorio_scope'
# what this process has said is off for want of a key
_said = set()


def get_headers_from_task(task):  # type: (celery.Task) -> Dict
    headers = task.request.headers or {}
    request = task.request or {}
    headers.update((request.get("properties") or {}).get("application_headers") or {})
    return headers


def _say_once(message):  # type: (str) -> None
    if message not in _said:
        _said.add(message)
        logger.debug(message)


def _can_sync():  # type: () -> bool
    """Whether monitor sync is on: an API key is set now (it can be set after initialize()).

    Pings and error tracking need only an ingest key, so without an API key this says so once, at DEBUG."""
    if monitorio.api_key:
        return True
    _say_once("[Monitor.io] no API key is set: monitor sync is off (set monitorio.api_key to turn it on)")
    return False


def _ping(monitor, **params):  # type: (Monitor, Dict) -> None
    """Ping when a key to ping with is set now. Without one this says so once, at DEBUG, instead of
    an error line for every ping."""
    if monitorio.api_key or monitorio.ingest_key:
        monitor.ping(**params)
    else:
        _say_once("[Monitor.io] no API key or ingest key is set: Celery task pings are off "
                  "(set monitorio.api_key or monitorio.ingest_key to turn them on)")


def initialize(app, celerybeat_only=False, api_key=None):  # type: (celery.Celery, bool, Optional[str]) -> None
    if api_key:
        monitorio.api_key = api_key

    if celerybeat_only:
        monitorio.celerybeat_only = True

    global celerybeat_startup
    global ping_monitor_before_task
    global ping_monitor_on_success
    global ping_monitor_on_failure
    global ping_monitor_on_retry
    global unbind_after_task

    def celerybeat_startup(sender, **kwargs):  # type: (celery.beat.Service, Dict) -> None
        # To avoid recursion, since restarting celerybeat will result in this
        # signal being called again, we disconnect the signal.
        beat_init.disconnect(celerybeat_startup, dispatch_uid=1)

        # without an API key there is nothing to sync: leave the schedule and beat as they are
        if not _can_sync():
            return

        # Must use the cached_property from scheduler so as not to re-open the shelve database
        scheduler = sender.scheduler  # type: celery.beat.Scheduler
        # Also need to use the property here, including for django-celery-beat
        schedules = scheduler.schedule
        monitors = []  # type: List[Dict[str, str]]

        add_periodic_task_deferred = []
        for name in schedules:
            if name.startswith('celery.'):
                continue
            entry = schedules[name]  # type: celery.beat.ScheduleEntry

            # ignore all celerybeat scheduled events with the Monitor.io/Cronitor exclusion header
            headers = entry.options.pop('headers', {})
            if headers.get('x-monitorio-exclude') in (True, 'true', 'True') or headers.get('x-cronitor-exclude') in (True, 'true', 'True'):
                logger.info("celerybeat entry '{}' ignored per exclusion header".format(name))
                continue

            item = entry.schedule  # type: celery.schedules.schedule
            if isinstance(item, crontab):
                monitorio_schedule = ('{0._orig_minute} {0._orig_hour} {0._orig_day_of_week} {0._orig_day_of_month} '
                                      '{0._orig_month_of_year}').format(item)
            elif isinstance(item, schedule):
                freq = item.run_every  # type: datetime.timedelta
                monitorio_schedule = 'every ' + humanize.precisedelta(freq)
            elif isinstance(item, solar):
                # We don't support solar schedules
                logger.warning("The monitorio-python celery module does not support "
                               "tasks using solar schedules. Task schedule '{}' will "
                               "not be monitored".format(name))
                continue
            else:
                logger.warning("The monitorio-python celery module does not support "
                               "schedules of type `{}`".format(type(item)))
                continue

            monitors.append({
                'type': 'job',
                'key': name,
                'schedule': monitorio_schedule,
            })

            headers.update({
                'x-monitorio-task-origin': 'celerybeat',
                'x-monitorio-celerybeat-name': name,
            })

            add_periodic_task_deferred.append(
                functools.partial(app.add_periodic_task,
                                  entry.schedule,
                                  # Setting headers in the signature
                                  # works better than in periodic task options
                                  app.tasks.get(entry.task).s().set(headers=headers),
                                  args=entry.args, kwargs=entry.kwargs,
                                  name=entry.name, **(entry.options or {}))
            )

        if isinstance(sender.scheduler, celery.beat.PersistentScheduler):
            # The celerybeat-schedule file with shelve gets corrupted really easily, so we need
            # to set up a tempfile instead.
            new_schedule = tempfile.NamedTemporaryFile()
            with open(sender.schedule_filename, 'rb') as current_schedule:
                shutil.copyfileobj(current_schedule, new_schedule)
            # We need to stop and restart celerybeat to get the task updates in place.
            # This isn't ideal, but seems to work.

            sender.stop()
            # Now, actually add all the periodic tasks to overwrite beat with the headers
            for task in add_periodic_task_deferred:
                task()
            # Then, restart celerybeat, on the new schedule file (copied from the old one)
            app.Beat(schedule=new_schedule.name).run()

        else:
            # For django-celery, etc., we don't need to stop and restart celerybeat
            for task in add_periodic_task_deferred:
                task()

        logger.debug("[Monitor.io] creating monitors: %s", [m['key'] for m in monitors])
        Monitor.put(monitors)

    beat_init.connect(celerybeat_startup, dispatch_uid=1)

    @task_prerun.connect
    def ping_monitor_before_task(sender, **kwargs):  # type: (celery.Task, Dict) -> None
        task_scope = scope.fresh()
        task_name = sender.name
        task_scope.processors.append(lambda event: event.update(transaction=task_name))
        setattr(sender.request, SCOPE_ATTRIBUTE, scope.enter(task_scope))
        headers = get_headers_from_task(sender)
        beat_name = headers.get('x-monitorio-celerybeat-name') or headers.get('x-cronitor-celerybeat-name')
        if beat_name:
            monitor = Monitor(beat_name)
        elif not monitorio.celerybeat_only:
            monitor = Monitor(sender.name)
        else:
            return

        setattr(sender.request, BINDING_ATTRIBUTE, capture.bind_job(monitor.key, sender.request.id, monitor.env))
        _ping(monitor, state=State.RUN, series=sender.request.id)

    @task_postrun.connect
    def unbind_after_task(sender, **kwargs):  # type: (celery.Task, Dict) -> None
        token = getattr(sender.request, BINDING_ATTRIBUTE, None)
        if token is not None:
            setattr(sender.request, BINDING_ATTRIBUTE, None)
            capture.unbind_job(token)
        scope_token = getattr(sender.request, SCOPE_ATTRIBUTE, None)
        if scope_token is not None:
            setattr(sender.request, SCOPE_ATTRIBUTE, None)
            scope.leave(scope_token)

    @task_success.connect
    def ping_monitor_on_success(sender, **kwargs):  # type: (celery.Task, Dict) -> None
        headers = get_headers_from_task(sender)
        beat_name = headers.get('x-monitorio-celerybeat-name') or headers.get('x-cronitor-celerybeat-name')
        if beat_name:
            monitor = Monitor(beat_name)
        elif not monitorio.celerybeat_only:
            monitor = Monitor(sender.name)
        else:
            return

        _ping(monitor, state=State.COMPLETE, series=sender.request.id)

    @task_failure.connect
    def ping_monitor_on_failure(sender,  # type: celery.Task
                                task_id,  # type: str
                                exception,  # type: Exception
                                args,  # type: Tuple
                                kwargs,  # type: Dict
                                traceback,
                                einfo,  # type: billiard.einfo.ExceptionInfo
                                **kwargs2  # type: Dict
                                ):
        headers = get_headers_from_task(sender)
        beat_name = headers.get('x-monitorio-celerybeat-name') or headers.get('x-cronitor-celerybeat-name')
        if beat_name:
            monitor = Monitor(beat_name)
        elif not monitorio.celerybeat_only:
            monitor = Monitor(sender.name)
        else:
            return

        try:
            _ping(monitor, state=State.FAIL, series=sender.request.id, message=str(exception))
        finally:
            expected = isinstance(exception, tuple(getattr(sender, 'throws', None) or ()))
            if monitorio.capture_exceptions and not expected:
                capture.capture_unhandled(exception, monitor=monitor.key, series=sender.request.id,
                                          env=monitor.env, mechanism='celery')

    @task_retry.connect
    def ping_monitor_on_retry(sender,  # type: celery.Task
                              request,  # type: celery.worker.request.Request
                              reason,  # type: Union[Exception, str]
                              einfo,  # type: billiard.einfo.ExceptionInfo
                              **kwargs,  # type: Dict
                              ):
        headers = get_headers_from_task(sender)
        beat_name = headers.get('x-monitorio-celerybeat-name') or headers.get('x-cronitor-celerybeat-name')
        if beat_name:
            monitor = Monitor(beat_name)
        elif not monitorio.celerybeat_only:
            monitor = Monitor(sender.name)
        else:
            return

        _ping(monitor, state=State.FAIL, series=sender.request.id, message=str(reason))
