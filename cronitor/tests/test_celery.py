import importlib
import sys
import types
from unittest.mock import MagicMock, patch

import cronitor
from cronitor.tests.test_capture import CaptureTestCase


class _Signal(object):
    def connect(self, receiver=None, **kwargs):
        return receiver


def _celery_stand_ins():
    """The celery modules that cronitor.celery imports, so these tests run without Celery."""
    modules = {name: types.ModuleType(name) for name in
               ('celery', 'celery.beat', 'celery.schedules', 'celery.signals')}
    modules['celery'].beat = modules['celery.beat']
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
        sys.modules.pop('cronitor.celery', None)
        self.celery = importlib.import_module('cronitor.celery')
        self.celery.initialize(MagicMock())

        ping = patch('cronitor.Monitor.ping')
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
        cronitor.capture_exceptions = False
        self._fail_task(ValueError('capture is off'))
        self.assertEqual(self.flushed_events(), [])

    def test_captures_inside_a_task_bind_to_it_and_its_own_scope_until_it_ends(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        cronitor.add_breadcrumb(message='inside the task')
        cronitor.capture_message('inside the task')
        self.celery.unbind_after_task(sender=self.task)
        cronitor.capture_message('after the task')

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
        sys.modules.pop('cronitor.celery', None)
        self.celery = importlib.import_module('cronitor.celery')
        self.celery.initialize(MagicMock())

        # the session that sends the pings: what it is given is what would go on the network
        session = patch('cronitor.Monitor._req')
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
