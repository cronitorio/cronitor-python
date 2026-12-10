import logging
import re
from unittest.mock import patch

import cronitor
from cronitor import capture
from cronitor.tests.test_capture import CaptureTestCase

HEX32 = re.compile(r'^[0-9a-f]{32}$')


class LogTestCase(CaptureTestCase):

    def setUp(self):
        super().setUp()
        # a task left bound by another test's Celery signal would label every line here
        token = capture._current_job.set(None)
        self.addCleanup(capture._current_job.reset, token)

    def flushed_logs(self):
        self.assertTrue(cronitor.flush(2.0))
        return [record for _, payload in self.send.items('log') for record in payload['items']]


class LogTests(LogTestCase):

    def test_log_is_sent_as_a_log_item_with_level_trace_and_attributes(self):
        cronitor.environment = 'staging'

        cronitor.log('payment declined', level='warning', order_id=42)

        headers, payload = self.send_items()[0]
        self.assertEqual('log', headers['type'])
        self.assertEqual(1, headers['item_count'])
        record = payload['items'][0]
        self.assertEqual('payment declined', record['body'])
        self.assertEqual('warn', record['level'])
        self.assertRegex(record['trace_id'], HEX32)
        self.assertIsInstance(record['timestamp'], float)
        self.assertEqual({'value': 42, 'type': 'integer'}, record['attributes']['order_id'])
        self.assertEqual({'value': 'staging', 'type': 'string'}, record['attributes']['sentry.environment'])

    def send_items(self):
        self.assertTrue(cronitor.flush(2.0))
        return self.send.items('log')

    def test_lines_logged_before_a_flush_travel_in_one_envelope(self):
        for n in range(3):
            cronitor.log('line %d' % n)

        self.assertEqual(['line 0', 'line 1', 'line 2'], [r['body'] for r in self.flushed_logs()])
        self.assertEqual(1, len(self.send.calls))

    def test_an_exception_and_a_log_of_one_context_share_a_trace_id(self):
        cronitor.log('before the error')
        try:
            raise ValueError('boom')
        except ValueError as e:
            cronitor.capture_exception(e)

        record = self.flushed_logs()[0]
        event = self.send.events()[0]
        self.assertEqual(record['trace_id'], event['contexts']['trace']['trace_id'])

    def test_lines_logged_in_a_job_carry_its_monitor_run_and_own_trace(self):
        cronitor.log('outside')

        @cronitor.job('nightly-export')
        def run():
            cronitor.log('exported 0 rows')

        with patch('cronitor.Monitor.ping'):
            run()

        outside, inside = self.flushed_logs()
        self.assertEqual('nightly-export', inside['attributes']['cronitor.monitor']['value'])
        self.assertTrue(inside['attributes']['cronitor.series']['value'])
        self.assertNotIn('cronitor.monitor', outside['attributes'])
        self.assertNotEqual(outside['trace_id'], inside['trace_id'])


class LoggingHandlerTests(LogTestCase):

    def setUp(self):
        super().setUp()
        self.logger = logging.getLogger('billing.tests')
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.handler = cronitor.LoggingHandler()
        self.logger.addHandler(self.handler)
        self.addCleanup(self.logger.removeHandler, self.handler)

    def test_stdlib_records_at_info_and_above_are_sent_with_the_logger_name(self):
        self.logger.debug('too quiet')
        self.logger.error('charge %s failed', 'ch_1')

        records = self.flushed_logs()
        self.assertEqual(['charge ch_1 failed'], [r['body'] for r in records])
        self.assertEqual('error', records[0]['level'])
        self.assertEqual('billing.tests', records[0]['attributes']['logger.name']['value'])

    def test_records_of_the_sdk_and_its_http_client_are_not_sent(self):
        for name in ('cronitor.ingest', 'urllib3.connectionpool'):
            self.handler.handle(logging.LogRecord(name, logging.WARNING, __file__, 1, 'own noise', None, None))

        self.assertEqual([], self.flushed_logs())
