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

        event = self.only_event()
        self.assertEqual(event['tags'], {'cronitor.monitor': 'tasks.import_orders', 'cronitor.series': 'task-id-1'})
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'celery', 'handled': False})

    def test_expected_task_errors_and_capture_exceptions_off_send_nothing(self):
        self.task.throws = (KeyError,)
        self._fail_task(KeyError('expected'))
        cronitor.capture_exceptions = False
        self._fail_task(ValueError('capture is off'))
        self.assertEqual(self.flushed_events(), [])

    def test_captures_inside_a_task_bind_to_it_until_it_ends(self):
        self.celery.ping_monitor_before_task(sender=self.task)
        cronitor.capture_message('inside the task')
        self.celery.unbind_after_task(sender=self.task)
        cronitor.capture_message('after the task')

        inside, after = self.flushed_events()
        self.assertEqual(inside['tags'], {'cronitor.monitor': 'tasks.import_orders', 'cronitor.series': 'task-id-1'})
        self.assertEqual(after['tags'], {})
