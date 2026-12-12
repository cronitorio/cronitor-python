import datetime
import importlib
import logging
import os
import sys
import tempfile
import types
from unittest.mock import MagicMock, patch

import monitorio
from monitorio.tests.test_capture import CaptureTestCase


class _Signal(object):
    def connect(self, receiver=None, **kwargs):
        return receiver

    def disconnect(self, receiver=None, **kwargs):
        pass


def _celery_stand_ins():
    """The celery modules that monitorio.celery imports, so these tests run without Celery."""
    modules = {name: types.ModuleType(name) for name in
               ('celery', 'celery.beat', 'celery.schedules', 'celery.signals')}
    modules['celery'].beat = modules['celery.beat']
    modules['celery.beat'].PersistentScheduler = type('PersistentScheduler', (), {})
    for name in ('crontab', 'schedule', 'solar'):
        setattr(modules['celery.schedules'], name, type(name, (), {}))
    for name in ('beat_init', 'task_prerun', 'task_postrun', 'task_failure', 'task_success', 'task_retry'):
        setattr(modules['celery.signals'], name, _Signal())
    return modules


class CeleryCaptureTests(CaptureTestCase):

    def setUp(self):
        super().setUp()
        modules = patch.dict(sys.modules, _celery_stand_ins())
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop('monitorio.celery', None)
        self.celery = importlib.import_module('monitorio.celery')
        self.celery.initialize(MagicMock())

        ping = patch('monitorio.Monitor.ping')
        ping.start()
        self.addCleanup(ping.stop)

        self.task = MagicMock(throws=())
        self.task.name = 'tasks.import_orders'
        self.task.request.id = 'task-id-1'
        self.task.request.headers = {}
        self.task.request.get.return_value = {}

    def _fail_task(self, error):
        self.celery.ping_monitor_on_failure(sender=self.task, task_id='task-id-1', exception=error, args=(),
                                            kwargs={}, traceback=error.__traceback__, einfo=None)

    def test_task_failure_sends_an_unhandled_event_bound_to_the_task(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        try:
            raise ValueError('task exploded')
        except ValueError as e:
            self._fail_task(e)
        self.celery.unbind_after_task(sender=self.task)

        event = self.only_event()
        self.assertEqual(event['tags'], {'cronitor.monitor': 'tasks.import_orders', 'cronitor.series': 'task-id-1'})
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'celery', 'handled': False})

    def test_expected_task_errors_and_capture_exceptions_off_send_nothing(self):
        self.task.throws = (KeyError,)
        self._fail_task(KeyError('expected'))
        monitorio.capture_exceptions = False
        self._fail_task(ValueError('capture is off'))
        self.assertEqual(self.flushed_events(), [])

    def test_captures_inside_a_task_bind_to_it_and_its_own_scope_until_it_ends(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        monitorio.add_breadcrumb(message='inside the task')
        monitorio.capture_message('inside the task')
        self.celery.unbind_after_task(sender=self.task)
        monitorio.capture_message('after the task')

        inside, after = self.flushed_events()
        self.assertEqual(inside['tags'], {'cronitor.monitor': 'tasks.import_orders', 'cronitor.series': 'task-id-1'})
        self.assertEqual(inside['transaction'], 'tasks.import_orders')
        self.assertIn('inside the task', [crumb.get('message') for crumb in inside['breadcrumbs']['values']])
        self.assertEqual(after['tags'], {})
        self.assertNotIn('transaction', after)
        self.assertNotIn('inside the task', [crumb.get('message') for crumb in after.get('breadcrumbs', {}).get('values', [])])


class CeleryPingMessageTests(CaptureTestCase):
    """The text of the exception of a failed or retried task is the message of its ping: without credentials."""

    SECRET_TEXT = 'broker gone: amqp://worker:hunter2@mq.test/jobs password=pw-12345 for ada@example.test'
    SCRUBBED_TEXT = 'broker gone: amqp://[Filtered]@mq.test/jobs password=[Filtered] for ada@example.test'

    def setUp(self):
        super().setUp()
        modules = patch.dict(sys.modules, _celery_stand_ins())
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop('monitorio.celery', None)
        self.celery = importlib.import_module('monitorio.celery')
        self.celery.initialize(MagicMock())

        # the session that sends the pings: what it is given is what would go on the network
        session = patch('monitorio.Monitor._req')
        self.session = session.start()
        self.addCleanup(session.stop)

        self.task = MagicMock(throws=())
        self.task.name = 'tasks.import_orders'
        self.task.request.id = 'task-id-1'
        self.task.request.headers = {}
        self.task.request.get.return_value = {}

    def sent(self):
        return [(sent.kwargs['params']['state'], sent.kwargs['params']['message'])
                for sent in self.session.get.call_args_list]

    def test_the_ping_of_a_failed_task(self):
        error = ValueError(self.SECRET_TEXT)
        self.celery.ping_monitor_on_failure(sender=self.task, task_id='task-id-1', exception=error, args=(),
                                            kwargs={}, traceback=None, einfo=None)
        self.assertEqual(self.sent(), [('fail', self.SCRUBBED_TEXT)])
        # the event of the same exception has the same text
        self.assertEqual(self.only_event()['exception']['values'][-1]['value'], self.SCRUBBED_TEXT)

    def test_the_ping_of_a_retried_task(self):
        self.celery.ping_monitor_on_retry(sender=self.task, request=self.task.request,
                                          reason=ConnectionError(self.SECRET_TEXT), einfo=None)
        self.celery.ping_monitor_on_retry(sender=self.task, request=self.task.request, reason=self.SECRET_TEXT,
                                          einfo=None)
        self.assertEqual(self.sent(), [('fail', self.SCRUBBED_TEXT)] * 2)


class CeleryWithoutApiKeyTests(CaptureTestCase):
    """An ingest key and no API key: pings and error events, no monitor sync, no error lines."""

    def setUp(self):
        super().setUp()
        monitorio.api_key = None
        modules = patch.dict(sys.modules, _celery_stand_ins())
        modules.start()
        self.addCleanup(modules.stop)
        sys.modules.pop('monitorio.celery', None)
        self.celery = importlib.import_module('monitorio.celery')
        self.app = MagicMock()
        self.celery.initialize(self.app)

        # the session that sends the pings: what it is given is what would go on the network
        session = patch('monitorio.Monitor._req')
        self.session = session.start()
        self.addCleanup(session.stop)
        put = patch('monitorio.Monitor.put')
        self.put = put.start()
        self.addCleanup(put.stop)

        self.task = MagicMock(throws=())
        self.task.name = 'tasks.import_orders'
        self.task.request.id = 'task-id-1'
        self.task.request.headers = {}
        self.task.request.get.return_value = {}

    def records(self, run):
        """Every record logged at DEBUG or higher while ``run`` runs, the SDK's own included."""
        sdk = logging.getLogger('monitorio')
        level = sdk.level
        sdk.setLevel(logging.DEBUG)
        self.addCleanup(sdk.setLevel, level)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger('test-start').debug('start')
            run()
        return logs.records[1:]

    def assertNothingAtWarningOrHigher(self, records):
        self.assertEqual([(r.name, r.getMessage()) for r in records if r.levelno >= logging.WARNING], [])

    def _succeed(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        self.celery.ping_monitor_on_success(sender=self.task)
        self.celery.unbind_after_task(sender=self.task)

    def _fail(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        try:
            raise ValueError('task exploded')
        except ValueError as e:
            self.celery.ping_monitor_on_failure(sender=self.task, task_id='task-id-1', exception=e, args=(),
                                                kwargs={}, traceback=e.__traceback__, einfo=None)
        self.celery.unbind_after_task(sender=self.task)

    def _retry(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        self.celery.ping_monitor_on_retry(sender=self.task, request=self.task.request,
                                          reason=ConnectionError('try again'), einfo=None)
        self.celery.unbind_after_task(sender=self.task)

    def test_tasks_ping_with_the_ingest_key(self):
        def run():
            self._succeed()
            self._fail()
            self._retry()
        self.assertNothingAtWarningOrHigher(self.records(run))
        sent = [(sent.kwargs['params']['state'], sent.kwargs['url']) for sent in self.session.get.call_args_list]
        url = 'https://ingest.monitor.io/p/%s/tasks.import_orders' % monitorio.ingest_key
        self.assertEqual(sent, [(state, url) for state in ('run', 'complete', 'run', 'fail', 'run', 'fail')])

    def test_the_failure_event_is_still_sent_bound_to_the_task(self):
        self._fail()
        event = self.only_event()
        self.assertEqual(event['tags'], {'cronitor.monitor': 'tasks.import_orders', 'cronitor.series': 'task-id-1'})
        self.assertEqual(event['transaction'], 'tasks.import_orders')
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'celery', 'handled': False})

    def test_without_either_key_no_ping_is_sent_and_one_debug_line_per_process_says_so(self):
        monitorio.ingest_key = None

        def run():
            self._succeed()
            self._fail()
            self._retry()
        records = self.records(run)
        self.assertNothingAtWarningOrHigher(records)
        self.session.get.assert_not_called()
        lines = [r.getMessage() for r in records if r.name == 'monitorio.celery']
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('no API key or ingest key', lines[0])

    def test_pings_start_when_the_key_is_set_after_initialize(self):
        monitorio.api_key = 'rest-api-key'
        self._succeed()
        self._fail()
        self.assertEqual([sent.kwargs['params']['state'] for sent in self.session.get.call_args_list],
                         ['run', 'complete', 'run', 'fail'])

    def _beat(self, scheduler):
        entry = MagicMock(options={'headers': {}}, args=(), kwargs={})
        entry.name = 'run-me-every-minute'
        entry.task = 'tasks.import_orders'
        entry.schedule = sys.modules['celery.schedules'].schedule()
        entry.schedule.run_every = datetime.timedelta(minutes=1)
        scheduler.schedule = {'run-me-every-minute': entry}
        sender = MagicMock()
        sender.scheduler = scheduler
        return sender, entry

    def test_beat_startup_without_a_key_syncs_nothing_and_leaves_the_schedule_alone(self):
        sender, entry = self._beat(MagicMock())
        self.assertNothingAtWarningOrHigher(self.records(lambda: self.celery.celerybeat_startup(sender)))
        self.put.assert_not_called()
        self.app.add_periodic_task.assert_not_called()
        sender.stop.assert_not_called()
        self.assertEqual(entry.options, {'headers': {}})

    def test_beat_startup_without_a_key_does_not_restart_beat_on_a_new_schedule_file(self):
        sender, entry = self._beat(sys.modules['celery.beat'].PersistentScheduler())
        with tempfile.NamedTemporaryFile(delete=False) as schedule_file:
            schedule_file.write(b'shelve')
        self.addCleanup(os.unlink, schedule_file.name)
        sender.schedule_filename = schedule_file.name
        self.celery.celerybeat_startup(sender)
        self.put.assert_not_called()
        sender.stop.assert_not_called()
        self.app.Beat.assert_not_called()

    def test_beat_startup_with_a_key_creates_the_monitors(self):
        monitorio.api_key = 'rest-api-key'
        sender, entry = self._beat(MagicMock())
        self.celery.celerybeat_startup(sender)
        self.put.assert_called_once_with([{'type': 'job', 'key': 'run-me-every-minute', 'schedule': 'every 1 minute'}])
        self.app.add_periodic_task.assert_called_once()
