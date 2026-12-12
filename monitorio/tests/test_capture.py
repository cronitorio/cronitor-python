import builtins
import collections
import datetime
import decimal
import enum
import json
import linecache
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import unittest

import requests
from unittest.mock import patch

import monitorio
from monitorio import capture, ingest
from monitorio.tests.envelope_parser import RecordingSend

FAKE_INGEST_KEY = 'capture_ingest_key_1234'
ENVELOPE_DSN = 'https://%s@ingest.monitor.io/1' % FAKE_INGEST_KEY
HEX32 = re.compile(r'^[0-9a-f]{32}$')
RFC3339_UTC = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$')
FRAME_KEYS = {'filename', 'abs_path', 'function', 'module', 'lineno',
              'context_line', 'pre_context', 'post_context', 'in_app'}


def _inner():
    raise ValueError('inner boom')


def _outer():
    try:
        _inner()
    except ValueError as e:
        raise RuntimeError('outer boom') from e


class CaptureTestCase(unittest.TestCase):
    """Installs a recording transport and known settings for each test."""

    def setUp(self):
        # every option is restored, so a test can set any of them
        self._saved = {name: getattr(monitorio, name) for name in monitorio.INIT_OPTIONS + ('_initialized',)}
        monitorio.api_key = 'rest-api-key'
        monitorio.ingest_key = FAKE_INGEST_KEY
        monitorio.ingest_url = ingest.DEFAULT_INGEST_URL
        monitorio.environment = None
        monitorio.release = None
        monitorio.capture_exceptions = True
        monitorio.include_local_variables = False
        monitorio._initialized = False
        self.send = RecordingSend()
        self._previous_transport = ingest.set_transport(ingest.Transport(send=self.send))

    def tearDown(self):
        ingest.set_transport(self._previous_transport)
        for name, value in self._saved.items():
            setattr(monitorio, name, value)

    def flushed_events(self):
        self.assertTrue(monitorio.flush(2.0))
        return self.send.events()

    def only_event(self):
        events = self.flushed_events()
        self.assertEqual(len(events), 1, events)
        return events[0]


class BeforeSendTests(CaptureTestCase):

    def test_before_send_can_change_the_event_and_gets_the_exception_as_a_hint(self):
        hints = []

        def before_send(event, hint):
            hints.append(hint)
            event['extra'].pop('ssn')
            event['tags']['scrubbed'] = 'yes'
            return event
        monitorio.before_send = before_send
        try:
            raise ValueError('x')
        except ValueError as e:
            event_id = monitorio.capture_exception(e, extra={'ssn': '078-05-1120', 'batch': 1})
        event = self.only_event()
        self.assertEqual((event['event_id'], event['extra'], event['tags']), (event_id, {'batch': 1}, {'scrubbed': 'yes'}))
        self.assertIs(hints[0]['exc_info'][0], ValueError)

    def test_before_send_returning_none_drops_the_event(self):
        monitorio.before_send = lambda event, hint: None if event['level'] == 'info' else event
        self.assertIsNone(monitorio.capture_message('noise'))
        self.assertIsNotNone(monitorio.capture_message('signal', level='warning'))
        self.assertEqual([event['message']['formatted'] for event in self.flushed_events()], ['signal'])

    def test_before_send_that_raises_drops_the_event(self):
        def before_send(event, hint):
            event['extra'].pop('ssn')
            raise RuntimeError('scrubber bug')        # after a partial scrub, or before any
        monitorio.before_send = before_send
        with self.assertLogs('monitorio.capture', 'WARNING') as logs:
            self.assertIsNone(monitorio.capture_message('lookup failed', extra={'ssn': '078-05-1120'}))
            try:
                raise ValueError('x')
            except ValueError as e:
                self.assertIsNone(monitorio.capture_exception(e, extra={'ssn': '078-05-1120'}))
                self.assertFalse(hasattr(e, capture.CAPTURED_ATTRIBUTE))
        self.assertEqual(self.flushed_events(), [])
        self.assertEqual(len(logs.records), 2)
        self.assertIn('before_send failed, the event was dropped', logs.output[0])
        self.assertNotIn('078-05-1120', ''.join(logs.output))


class SampleRateTests(CaptureTestCase):

    def sent(self, count=20):
        ids = [monitorio.capture_message('hello %d' % i) for i in range(count)]
        return len([event_id for event_id in ids if event_id])

    def test_rate_decides_the_share_of_events_sent(self):
        monitorio.init(integrations=False, sample_rate=0)
        self.assertEqual(self.sent(), 0)
        monitorio.init(integrations=False, sample_rate=1)
        self.assertEqual(self.sent(), 20)
        monitorio.init(integrations=False, sample_rate=0.5)
        with patch('random.random', side_effect=[0.49, 0.5, 0.99, 0.0]):
            self.assertEqual([bool(monitorio.capture_message('m')) for _ in range(4)], [True, False, False, True])
        self.assertEqual(len(self.flushed_events()), 22)

    def test_a_string_rate_from_the_environment_is_read_as_a_number(self):
        monitorio.init(integrations=False, sample_rate='0.5')
        self.assertEqual(monitorio.sample_rate, 0.5)
        with patch('random.random', side_effect=[0.49, 0.5]):
            self.assertEqual([bool(monitorio.capture_message('m')) for _ in range(2)], [True, False])
        monitorio.sample_rate = '1.0'                      # assigned directly, without init()
        self.assertEqual(self.sent(), 20)

    def test_a_rate_that_is_not_a_number_from_0_to_1_is_rejected_with_a_warning(self):
        for bad in ('half', 7, -0.1, float('nan'), [0.5]):
            with self.assertLogs('monitorio', 'WARNING') as logs:
                monitorio.init(integrations=False, sample_rate=bad)
            self.assertIn('sample_rate', logs.output[0])
            self.assertEqual(monitorio.sample_rate, 1.0)
        monitorio.sample_rate = 'half'                     # assigned directly: warned about once, events still sent
        with self.assertLogs('monitorio.capture', 'WARNING') as logs:
            self.assertEqual(self.sent(), 20)
        self.assertEqual(len(logs.records), 1)


class PackageLoggerTests(unittest.TestCase):

    def test_monitorio_logger_is_stdlib_logger(self):
        self.assertIsInstance(monitorio.logger, logging.Logger)
        self.assertIs(monitorio.logger, logging.getLogger('monitorio'))
        self.assertFalse(hasattr(monitorio, 'LogHandler'))
        self.assertFalse(hasattr(monitorio, 'service'))


class CaptureExceptionTests(CaptureTestCase):

    def test_chained_cause_is_two_values_oldest_first(self):
        try:
            _outer()
        except RuntimeError as e:
            event_id = monitorio.capture_exception(e)

        self.assertRegex(event_id, HEX32)
        self.assertTrue(monitorio.flush(2.0))
        header, items = self.send.envelopes()[0]
        self.assertEqual(header['event_id'], event_id)
        self.assertEqual(header['dsn'], ENVELOPE_DSN)
        self.assertEqual([h['type'] for h, _ in items], ['event'])
        event = items[0][1]
        self.assertEqual(event['event_id'], event_id)

        values = event['exception']['values']
        self.assertEqual([v['type'] for v in values], ['ValueError', 'RuntimeError'])
        self.assertEqual([v['value'] for v in values], ['inner boom', 'outer boom'])
        self.assertEqual([v['module'] for v in values], [None, None])
        for value in values:
            self.assertEqual(value['mechanism'], {'type': 'generic', 'handled': True})

        cause_frames = values[0]['stacktrace']['frames']
        self.assertEqual([f['function'] for f in cause_frames], ['_outer', '_inner'])
        self.assertEqual(cause_frames[-1]['context_line'].strip(), "raise ValueError('inner boom')")
        self.assertEqual(cause_frames[-1]['pre_context'][-1].strip(), 'def _inner():')

        frames = values[1]['stacktrace']['frames']
        self.assertEqual([f['function'] for f in frames],
                         ['test_chained_cause_is_two_values_oldest_first', '_outer'])
        self.assertEqual(frames[-1]['context_line'].strip(), "raise RuntimeError('outer boom') from e")

        here = os.path.abspath(__file__)
        for frame in cause_frames + frames:
            self.assertEqual(set(frame), FRAME_KEYS)
            self.assertEqual(frame['abs_path'], here)
            self.assertEqual(frame['filename'], os.path.join('monitorio', 'tests', 'test_capture.py'))
            self.assertEqual(frame['module'], __name__)
            self.assertIsInstance(frame['lineno'], int)
            self.assertTrue(frame['in_app'])
            self.assertEqual(len(frame['pre_context']), 5)
            self.assertLessEqual(len(frame['post_context']), 5)

    def test_local_variables_are_opt_in_with_sensitive_names_and_card_numbers_filtered(self):
        monitorio.include_local_variables = True

        def charge():
            amount = 49
            api_token = 'sk_live_abc'
            user_password = 'hunter2'
            card = '4242 4242 4242 4242'
            raise ValueError('declined')
        try:
            charge()
        except ValueError as e:
            monitorio.capture_exception(e)
        frame_vars = self.only_event()['exception']['values'][0]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars, {'amount': '49', 'api_token': '[Filtered]', 'user_password': '[Filtered]',
                                      'card': '[Filtered]'})

    def test_request_shaped_locals_are_never_serialized_and_nested_keys_are_scrubbed(self):
        monitorio.include_local_variables = True

        def handle():
            environ = {'wsgi.version': (1, 0), 'REQUEST_METHOD': 'GET', 'HTTP_AUTHORIZATION': 'Bearer environ-token',
                       'REMOTE_ADDR': '203.0.113.9'}
            scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'client': ('203.0.113.9', 5000),
                     'headers': [(b'authorization', b'Bearer scope-token')]}
            headers = [(b'host', b'shop.test'), (b'authorization', b'Bearer pair-token'),
                       (b'x-forwarded-for', b'198.51.100.7'), ('X-Api-Key', 'pair-key')]
            meta = {'HTTP_COOKIE': 'sessionid=meta-cookie', 'HTTP_X_API_KEY': 'meta-key', 'REMOTE_ADDR': '198.51.100.7',
                    'PATH_INFO': '/orders'}
            payload = {'username': 'ada', 'login': {'password': 'nested-pw', 'otp': 123456},
                       'lines': [{'number': '4242424242424242'}]}
            raw_body = b'{"username": "ada", "password": "raw-pw"}'
            form = 'username=ada&password=form-pw&next=/home'
            header_line = 'Authorization: Bearer line-token'
            amount = 49
            raise ValueError('declined')
        try:
            handle()
        except ValueError as e:
            monitorio.capture_exception(e)
        frame_vars = self.only_event()['exception']['values'][0]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars['environ'], '<WSGI environ>')
        self.assertEqual(frame_vars['scope'], '<ASGI scope>')
        self.assertEqual(frame_vars['headers'], "[(b'host', b'shop.test'), (b'authorization', [Filtered]), "
                                                "(b'x-forwarded-for', [Filtered]), ('X-Api-Key', [Filtered])]")
        self.assertEqual(frame_vars['meta'], "{'HTTP_COOKIE': [Filtered], 'HTTP_X_API_KEY': [Filtered], "
                                             "'REMOTE_ADDR': [Filtered], 'PATH_INFO': '/orders'}")
        self.assertEqual(frame_vars['payload'], "{'username': 'ada', 'login': {'password': [Filtered], 'otp': [Filtered]}, "
                                                "'lines': [{'number': [Filtered]}]}")
        self.assertEqual(frame_vars['raw_body'], 'b\'{"username": "ada", "password": "[Filtered]"}\'')
        self.assertEqual(frame_vars['form'], "'username=ada&password=[Filtered]&next=/home'")
        self.assertEqual(frame_vars['header_line'], "'Authorization: [Filtered]'")
        self.assertEqual(frame_vars['amount'], '49')
        text = json.dumps(frame_vars)
        for secret in ('token', '-pw', 'meta-', 'pair-key', '203.0.113.9', '198.51.100.7'):
            self.assertNotIn(secret, text)

    def test_repr_is_only_called_on_plain_data_and_other_objects_are_named_by_type(self):
        monitorio.include_local_variables = True
        calls = []

        class LazyRows(object):
            """Stands in for a QuerySet: looking at it in any way would run a query."""

            def __repr__(self):
                calls.append('repr')
                return '<LazyRows [row with secret]>'

            def __str__(self):
                calls.append('str')
                return 'rows'

            def __iter__(self):
                calls.append('iter')
                return iter(['row with secret'])

            def __len__(self):
                calls.append('len')
                return 1

        class Color(enum.Enum):
            RED = 1

        def work():
            rows = LazyRows()
            nested = {'rows': [LazyRows()], 'when': datetime.date(2026, 12, 9)}
            ordered = collections.OrderedDict(a=1)
            price = decimal.Decimal('9.99')
            color = Color.RED
            error = KeyError('k')
            function, cls, module = len, LazyRows, json
            raise ValueError('boom')
        try:
            work()
        except ValueError as e:
            monitorio.capture_exception(e)
        frame_vars = self.only_event()['exception']['values'][0]['stacktrace']['frames'][-1]['vars']
        marker = '<%s.LazyRows>' % __name__
        self.assertEqual(calls, [])
        self.assertEqual(frame_vars, {
            'rows': marker, 'nested': "{'rows': [%s], 'when': datetime.date(2026, 12, 9)}" % marker,
            'ordered': "{'a': 1}", 'price': "Decimal('9.99')", 'color': '<Color.RED>', 'error': '<KeyError>',
            'function': '<function len>', 'cls': "<class '%s.LazyRows'>" % __name__, 'module': "<module 'json'>",
            'LazyRows': "<class '%s.LazyRows'>" % __name__, 'Color': "<class '%s.Color'>" % __name__,
        })

    def test_client_addresses_in_locals_are_kept_with_send_default_pii(self):
        monitorio.include_local_variables = True

        def handle():
            meta = {'REMOTE_ADDR': '198.51.100.7', 'HTTP_AUTHORIZATION': 'Bearer meta-token'}
            raise ValueError('declined')
        try:
            with patch.object(monitorio, 'send_default_pii', True):
                handle()
        except ValueError as e:
            with patch.object(monitorio, 'send_default_pii', True):
                monitorio.capture_exception(e)
        frame_vars = self.only_event()['exception']['values'][0]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars['meta'], "{'REMOTE_ADDR': '198.51.100.7', 'HTTP_AUTHORIZATION': [Filtered]}")

    def test_runtime_and_os_contexts_are_only_added_after_init(self):
        monitorio.capture_message('before init')
        with patch.object(monitorio, 'release', None):
            monitorio.init(integrations=False, release='1.2.3')
            self.assertEqual(monitorio.release, '1.2.3')
        monitorio.capture_message('after init')
        before, after = self.flushed_events()
        self.assertNotIn('contexts', before)
        self.assertEqual(set(after['contexts']), {'runtime', 'os'})
        self.assertEqual(after['contexts']['runtime']['name'], platform.python_implementation())

    def test_implicit_context_is_chained(self):
        try:
            try:
                raise KeyError('first')
            except KeyError:
                raise TypeError('second')
        except TypeError as e:
            monitorio.capture_exception(e)
        values = self.only_event()['exception']['values']
        self.assertEqual([v['type'] for v in values], ['KeyError', 'TypeError'])

    def test_raise_from_none_suppresses_context(self):
        try:
            try:
                raise KeyError('first')
            except KeyError:
                raise TypeError('second') from None
        except TypeError as e:
            monitorio.capture_exception(e)
        values = self.only_event()['exception']['values']
        self.assertEqual([v['type'] for v in values], ['TypeError'])

    @unittest.skipUnless(hasattr(builtins, 'ExceptionGroup'), 'needs ExceptionGroup')
    def test_exception_group_members_are_sent_ahead_of_the_group(self):
        try:
            try:
                raise KeyError('first cause')
            except KeyError as e:
                first = e
            raise ExceptionGroup('unhandled errors in a TaskGroup', [first, ValueError('second cause')])
        except Exception as e:
            monitorio.capture_exception(e)

        values = self.only_event()['exception']['values']
        self.assertEqual([v['type'] for v in values], ['ValueError', 'KeyError', 'ExceptionGroup'])
        self.assertEqual(values[1]['stacktrace']['frames'][-1]['context_line'].strip(), "raise KeyError('first cause')")

    def test_custom_exception_module(self):
        try:
            raise monitorio.APIError('nope')
        except monitorio.APIError as e:
            monitorio.capture_exception(e)
        value = self.only_event()['exception']['values'][0]
        self.assertEqual(value['type'], 'APIError')
        self.assertEqual(value['module'], 'monitorio')

    def test_library_frames_are_not_in_app(self):
        try:
            json.loads('{not json')
        except ValueError as e:
            monitorio.capture_exception(e)
        frames = self.only_event()['exception']['values'][-1]['stacktrace']['frames']
        self.assertTrue(frames[0]['in_app'])
        self.assertTrue(frames[-1]['abs_path'].endswith(os.path.join('json', 'decoder.py')))
        self.assertFalse(frames[-1]['in_app'])
        self.assertEqual(frames[-1]['module'], 'json.decoder')

    def test_in_app_rules(self):
        from monitorio.capture import _in_app
        self.assertFalse(_in_app('/venv/lib/python3.8/site-packages/requests/api.py'))
        self.assertFalse(_in_app('/usr/lib/python3/dist-packages/yaml/__init__.py'))
        self.assertFalse(_in_app(json.__file__))
        self.assertFalse(_in_app('<frozen importlib._bootstrap>'))
        self.assertTrue(_in_app('/srv/app/jobs/nightly.py'))

    def test_defaults_to_current_exception(self):
        try:
            raise LookupError('current')
        except LookupError:
            event_id = monitorio.capture_exception()
        event = self.only_event()
        self.assertEqual(event['event_id'], event_id)
        self.assertEqual(event['exception']['values'][0]['type'], 'LookupError')

    def test_no_current_exception_sends_nothing(self):
        self.assertIsNone(monitorio.capture_exception())
        self.assertEqual(self.flushed_events(), [])

    def test_event_fields(self):
        monitorio.environment = 'production'
        monitorio.release = '1.2.3'
        try:
            raise ValueError('x')
        except ValueError as e:
            monitorio.capture_exception(e, level='fatal')
        event = self.only_event()
        self.assertRegex(event['timestamp'], RFC3339_UTC)
        self.assertEqual(event['platform'], 'python')
        self.assertEqual(event['level'], 'fatal')
        self.assertEqual(event['server_name'], socket.gethostname())
        self.assertEqual(event['environment'], 'production')
        self.assertEqual(event['release'], '1.2.3')
        self.assertEqual(event['sdk'], {'name': 'monitorio-python', 'version': ingest.SDK_VERSION})
        self.assertEqual(event['tags'], {})
        self.assertEqual(event['extra'], {})
        self.assertNotIn('fingerprint', event)

    def test_fingerprint_string_and_list(self):
        try:
            raise ValueError('a')
        except ValueError as e:
            monitorio.capture_exception(e, fingerprint='custom-group')
        try:
            raise ValueError('b')
        except ValueError as e:
            monitorio.capture_exception(e, fingerprint=['billing', 'timeout', 504])
        first, second = self.flushed_events()
        self.assertEqual(first['fingerprint'], ['custom-group'])
        self.assertEqual(second['fingerprint'], ['billing', 'timeout', '504'])

    def test_optional_fields_omitted_when_unset(self):
        monitorio.capture_message('hello')
        event = self.only_event()
        self.assertNotIn('environment', event)
        self.assertNotIn('release', event)
        self.assertNotIn('fingerprint', event)

    def test_value_is_truncated(self):
        try:
            raise ValueError('v' * 5000)
        except ValueError as e:
            monitorio.capture_exception(e)
        self.assertEqual(len(self.only_event()['exception']['values'][0]['value']), 4000)

    def test_deep_recursion_keeps_both_ends(self):
        def recurse(n):
            if n == 0:
                raise ValueError('bottom')
            return recurse(n - 1)
        try:
            recurse(300)
        except ValueError as e:
            monitorio.capture_exception(e)
        frames = self.only_event()['exception']['values'][0]['stacktrace']['frames']
        self.assertLessEqual(len(frames), 100)
        self.assertEqual(frames[0]['function'], 'test_deep_recursion_keeps_both_ends')
        self.assertEqual(frames[-1]['context_line'].strip(), "raise ValueError('bottom')")

    def test_not_an_exception_sends_nothing(self):
        with self.assertLogs('monitorio.capture', 'WARNING'):
            self.assertIsNone(monitorio.capture_exception('not an exception'))
        self.assertEqual(self.flushed_events(), [])

    def test_no_ingest_key_sends_nothing(self):
        monitorio.ingest_key = None
        try:
            raise ValueError('x')
        except ValueError as e:
            with self.assertLogs('monitorio.ingest', 'ERROR'):
                self.assertIsNone(monitorio.capture_exception(e))
        self.assertEqual(self.flushed_events(), [])

    def test_huge_extra_is_dropped_to_fit_the_size_limit(self):
        monitorio.include_local_variables = True
        try:
            raise ValueError('x')
        except ValueError as e:
            event_id = monitorio.capture_exception(e, extra={'blob': 'x' * 2000000})
        self.assertRegex(event_id, HEX32)
        event = self.only_event()
        self.assertEqual(event['extra'], {'_trimmed': 'local variables dropped; source context dropped; extra dropped: event over 200 KB'})
        frame = event['exception']['values'][0]['stacktrace']['frames'][-1]
        self.assertEqual(frame['context_line'].strip(), "raise ValueError('x')")
        self.assertNotIn('pre_context', frame)

    def test_many_chained_frames_are_trimmed_to_fit(self):
        monitorio.include_local_variables = True
        def recurse(n, i):
            if n == 0:
                raise ValueError('bottom %d' % i)
            return recurse(n - 1, i)

        def chain(i):
            try:
                recurse(150, i)
            except ValueError as e:
                if i == 0:
                    raise
                try:
                    chain(i - 1)
                except ValueError as cause:
                    raise e from cause

        try:
            chain(9)
        except ValueError as e:
            with patch('monitorio.ingest.MAX_EVENT_BYTES', 60000):
                monitorio.capture_exception(e, extra={'batch': 42})
        self.assertTrue(monitorio.flush(2.0))
        item_header, event = self.send.items('event')[0]
        self.assertLessEqual(item_header['length'], 60000)
        values = event['exception']['values']
        self.assertEqual(len(values), 10)
        # how many frames fit in 60000 bytes depends on the length of the path of this file, which
        # every frame carries; that the event fits must not
        counts = {len(value['stacktrace']['frames']) for value in values}
        self.assertEqual(len(counts), 1)
        self.assertIn(counts.pop(), (20, 10, 5))
        for value in values:
            frames = value['stacktrace']['frames']
            self.assertEqual(frames[-1]['context_line'].strip(), "raise ValueError('bottom %d' % i)")
        self.assertTrue(event['extra']['_trimmed'].startswith(
            'local variables dropped; source context dropped; extra dropped; frames cut to the last '))


MAIN_SCRIPT = r'''
import gzip, json
import monitorio
from monitorio import ingest

sent = []


class Response(object):
    status_code = 200
    headers = {}


ingest.set_transport(ingest.Transport(send=lambda url, data, headers, timeout: sent.append(data) or Response()))
monitorio.ingest_key = 'a' * 32
try:
    raise ValueError('from the job')
except ValueError as e:
    monitorio.capture_exception(e)
monitorio.flush(2)
event = json.loads(gzip.decompress(sent[0]).split(b'\n')[2])
print(json.dumps(event['exception']['values'][0]['stacktrace']['frames'][-1]))
'''


class SourceContextTests(CaptureTestCase):
    """Source lines are only read from Python source files, so that a code object cannot name the file to send."""

    CRAFTED = 'first = 1\nsecond = 2\nraise ValueError("crafted")\nfourth = 4\n'
    NOT_SOURCE = 'SECRET-LINE-1\nSECRET-LINE-2\nSECRET-LINE-3\nSECRET-LINE-4\n'

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.addCleanup(linecache.clearcache)

    def write(self, name, text):
        path = os.path.join(self.directory, name)
        with open(path, 'w') as handle:
            handle.write(text)
        return path

    def crash_frame(self, filename):
        """The last frame of the event for code that says it comes from ``filename`` and raises on its line 3."""
        try:
            exec(compile(self.CRAFTED, filename, 'exec'), {'__name__': 'crafted', '__file__': filename})
        except ValueError as e:
            monitorio.capture_exception(e)
        event = self.flushed_events()[-1]
        frame = event['exception']['values'][0]['stacktrace']['frames'][-1]
        self.assertEqual((frame['abs_path'], frame['lineno']), (filename, 3))
        return frame, json.dumps(event)

    def assert_no_context(self, frame):
        self.assertEqual((frame['context_line'], frame['pre_context'], frame['post_context']), (None, [], []))

    def test_a_file_that_is_not_python_source_is_not_read(self):
        for name in ('settings.cfg', 'secrets.txt', 'id_rsa', 'page.html'):
            frame, text = self.crash_frame(self.write(name, self.NOT_SOURCE))
            self.assert_no_context(frame)
            self.assertNotIn('SECRET-LINE', text)

    def test_a_python_file_is_read(self):
        frame, _ = self.crash_frame(self.write('job.py', self.CRAFTED))
        self.assertEqual((frame['pre_context'], frame['context_line'], frame['post_context']),
                         (['first = 1', 'second = 2'], 'raise ValueError("crafted")', ['fourth = 4']))

    def test_a_python_file_over_the_size_limit_is_not_read(self):
        path = self.write('generated.py', self.CRAFTED + '# padding\n' * 100)
        with patch.object(capture, 'MAX_SOURCE_BYTES', os.path.getsize(path) - 1):
            frame, _ = self.crash_frame(path)
            self.assert_no_context(frame)
        with patch.object(capture, 'MAX_SOURCE_BYTES', os.path.getsize(path)):
            frame, _ = self.crash_frame(path)
            self.assertEqual(frame['context_line'], 'raise ValueError("crafted")')

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'needs os.mkfifo')
    def test_something_that_is_not_a_regular_file_is_not_opened(self):
        # opening a pipe for reading would block for as long as nothing writes to it
        pipe = os.path.join(self.directory, 'pipe.py')
        os.mkfifo(pipe)
        self.assertFalse(capture._is_source(pipe))
        self.assertFalse(capture._is_source(self.directory))
        self.assertTrue(capture._is_source(self.write('real.py', self.CRAFTED)))

    def test_source_that_was_never_a_file_is_still_shown_when_linecache_knows_it(self):
        # what doctest, IPython and the interactive interpreter do for the code they compile
        name = '<generated-by-the-test>'
        linecache.cache[name] = (len(self.CRAFTED), None, self.CRAFTED.splitlines(True), name)
        frame, _ = self.crash_frame(name)
        self.assertEqual(frame['context_line'], 'raise ValueError("crafted")')
        frame, _ = self.crash_frame('<string>')
        self.assert_no_context(frame)

    def test_the_script_python_was_started_with_is_read_whatever_its_name(self):
        # a cron job is often a script without an extension: /usr/local/bin/nightly-backup
        script = self.write('nightly-backup', MAIN_SCRIPT)
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env = {name: value for name, value in os.environ.items() if not name.startswith(('CRONITOR_', 'MONITORIO_'))}
        result = subprocess.run([sys.executable, script], env=dict(env, PYTHONPATH=root), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        frame = json.loads(result.stdout)
        self.assertEqual((frame['abs_path'], frame['context_line']), (script, "    raise ValueError('from the job')"))


class CaptureMessageTests(CaptureTestCase):

    def test_message_event(self):
        event_id = monitorio.capture_message('disk almost full')
        self.assertTrue(monitorio.flush(2.0))
        header, items = self.send.envelopes()[0]
        self.assertEqual(header['event_id'], event_id)
        event = items[0][1]
        self.assertEqual(event['message'], {'formatted': 'disk almost full'})
        self.assertEqual(event['level'], 'info')
        self.assertNotIn('exception', event)
        self.assertNotIn('fingerprint', event)

    def test_fingerprint_string_and_list(self):
        monitorio.capture_message('first', fingerprint='disk-warning')
        monitorio.capture_message('second', fingerprint=['disk', '/var'])
        first, second = self.flushed_events()
        self.assertEqual(first['fingerprint'], ['disk-warning'])
        self.assertEqual(second['fingerprint'], ['disk', '/var'])

    def test_level_and_truncation(self):
        monitorio.capture_message('m' * 5000, level='warning')
        event = self.only_event()
        self.assertEqual(event['level'], 'warning')
        self.assertEqual(len(event['message']['formatted']), 4000)

    def test_fingerprint_release_and_environment_are_capped(self):
        monitorio.release = 'r' * 1000
        monitorio.environment = 'e' * 1000
        monitorio.capture_message('m', fingerprint=['f' * 5000] * 40)
        event = self.only_event()
        self.assertEqual([len(part) for part in event['fingerprint']], [1024] * 32)
        self.assertEqual((len(event['release']), len(event['environment'])), (255, 255))

    def test_tags_extra_and_bindings(self):
        monitorio.capture_message('hi', monitor='nightly-backup', series='run-1',
                                 tags={'region': 'us-east-1', 'attempt': 2}, extra={'rows': [1, 2], 'obj': object()})
        event = self.only_event()
        self.assertEqual(event['tags'], {
            'cronitor.monitor': 'nightly-backup',
            'cronitor.series': 'run-1',
            'region': 'us-east-1',
            'attempt': '2',
        })
        self.assertEqual(event['extra']['rows'], [1, 2])
        self.assertTrue(event['extra']['obj'].startswith('<object object'))

    def test_extra_with_non_finite_floats_and_cycles_is_valid_json(self):
        circular = {'name': 'loop'}
        circular['self'] = circular
        monitorio.capture_message('hi', extra={'ratio': float('nan'), 'nested': {'limit': float('-inf')},
                                              'circular': circular, 'pairs': {(1, 2): 'tuple key', 'ok': 1}})
        extra = self.only_event()['extra']
        self.assertEqual(extra['ratio'], 'nan')
        self.assertEqual(extra['nested'], {'limit': '-inf'})
        self.assertEqual(extra['circular']['name'], 'loop')
        self.assertEqual(extra['pairs'], {'ok': 1})

    def test_binding_tags_from_tags_dict(self):
        monitorio.capture_message('hi', tags={'cronitor.monitor': 'from-tags'})
        self.assertEqual(self.only_event()['tags'], {'cronitor.monitor': 'from-tags'})

    def test_tags_are_capped_and_bindings_kept(self):
        tags = {'t%02d' % i: 'v' for i in range(80)}
        tags['long'] = 'x' * 1000
        tags['k' * 100] = 'y'
        monitorio.capture_message('hi', monitor='m', series='s', tags=tags)
        event_tags = self.only_event()['tags']
        self.assertEqual(len(event_tags), 50)
        self.assertEqual(event_tags['cronitor.monitor'], 'm')
        self.assertEqual(event_tags['cronitor.series'], 's')
        self.assertTrue(all(len(k) <= 64 and len(v) <= 400 for k, v in event_tags.items()))


class MonitorCaptureTests(CaptureTestCase):

    def test_monitor_capture_exception_binds_key_env_and_uses_module_ingest_key(self):
        monitor = monitorio.Monitor('nightly-backup', env='staging', api_key='monitor-rest-key')
        try:
            raise ValueError('x')
        except ValueError:
            event_id = monitor.capture_exception(series='abc', tags={'a': 'b'}, fingerprint='fp-1')
        event = self.only_event()
        self.assertEqual(event['event_id'], event_id)
        self.assertEqual(event['environment'], 'staging')
        self.assertEqual(event['tags'], {'cronitor.monitor': 'nightly-backup', 'cronitor.series': 'abc', 'a': 'b'})
        self.assertEqual(event['fingerprint'], ['fp-1'])
        self.assertIn('sentry_key=%s,' % FAKE_INGEST_KEY, self.send.calls[0].headers['X-Sentry-Auth'])

    def test_monitor_capture_message(self):
        monitorio.environment = 'production'
        monitorio.Monitor('heartbeat').capture_message('checked in', level='warning', fingerprint=['hb'])
        event = self.only_event()
        self.assertEqual(event['message'], {'formatted': 'checked in'})
        self.assertEqual(event['level'], 'warning')
        self.assertEqual(event['environment'], 'production')
        self.assertEqual(event['tags'], {'cronitor.monitor': 'heartbeat'})
        self.assertEqual(event['fingerprint'], ['hb'])


@monitorio.job('capture-job-test')
def _successful_job():
    return 'done'


@monitorio.job('capture-job-test')
def _failing_job():
    raise ValueError('job exploded')


@monitorio.job('capture-job-test', capture_exceptions=False)
def _failing_job_no_capture():
    raise ValueError('not captured')


@monitorio.job('capture-job-test', capture_exceptions=True)
def _failing_job_force_capture():
    raise ValueError('force captured')


@monitorio.job('capture-job-test', env='staging')
def _job_that_reports():
    monitorio.capture_message('inside the job')
    try:
        raise KeyError('handled inside')
    except KeyError as e:
        monitorio.capture_exception(e)
    monitorio.capture_message('other monitor', monitor='someone-else')
    return 'ok'


@monitorio.job('capture-job-test')
def _job_that_reports_then_fails():
    try:
        raise ValueError('reported by hand')
    except ValueError as e:
        monitorio.capture_exception(e, tags={'region': 'us-east-1'})
        raise


@monitorio.job('capture-outer-job-test')
def _job_that_calls_a_failing_job():
    _failing_job()


class _HostileError(Exception):
    def __getattr__(self, name):
        raise RuntimeError('no attribute access')


@monitorio.job('capture-job-test')
def _job_with_a_hostile_error():
    raise _HostileError('still the job error')


class JobTests(CaptureTestCase):

    def setUp(self):
        super().setUp()
        patcher = patch('monitorio.Monitor.ping')
        self.ping = patcher.start()
        self.addCleanup(patcher.stop)

    def _ping_calls(self, state):
        return [c for c in self.ping.call_args_list if c.kwargs.get('state') == state]

    def test_success_sends_no_event(self):
        self.assertEqual(_successful_job(), 'done')
        self.assertEqual(len(self._ping_calls('complete')), 1)
        self.assertEqual(self.flushed_events(), [])

    def test_ping_failures_never_reach_the_job(self):
        self.ping.side_effect = requests.ConnectionError('telemetry host down')
        self.assertEqual(_successful_job(), 'done')
        self.assertEqual(len(self._ping_calls('run')), 1)
        self.assertEqual(len(self._ping_calls('complete')), 1)

    def test_ping_failure_warning_leaves_out_the_api_key(self):
        self.ping.side_effect = requests.ConnectionError('Max retries exceeded with url: /p/rest-api-key/job')
        with self.assertLogs('monitorio', 'WARNING') as logs:
            _successful_job()
        output = '\n'.join(logs.output)
        self.assertIn('ConnectionError', output)
        self.assertNotIn('rest-api-key', output)

    def test_ping_failure_still_captures_the_exception(self):
        self.ping.side_effect = requests.ConnectionError('telemetry host down')
        with self.assertRaises(ValueError):
            _failing_job()
        self.assertEqual(self.only_event()['exception']['values'][-1]['type'], 'ValueError')

    def test_failure_sends_fail_ping_then_unhandled_event_with_same_series(self):
        order = []
        self.ping.side_effect = lambda **params: order.append('ping:' + params['state'])
        real_submit = ingest.submit_event

        def submit(event):
            order.append('event')
            return real_submit(event)

        with patch('monitorio.ingest.submit_event', side_effect=submit):
            with self.assertRaises(ValueError):
                _failing_job()

        self.assertEqual(order, ['ping:run', 'ping:fail', 'event'])
        fail = self._ping_calls('fail')[0]
        series = fail.kwargs['series']
        self.assertEqual(self._ping_calls('run')[0].kwargs['series'], series)

        event = self.only_event()
        self.assertEqual(event['level'], 'error')
        self.assertEqual(event['tags'], {'cronitor.monitor': 'capture-job-test', 'cronitor.series': str(series)})
        values = event['exception']['values']
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]['type'], 'ValueError')
        self.assertEqual(values[0]['value'], 'job exploded')
        self.assertEqual(values[0]['mechanism'], {'type': 'monitorio.job', 'handled': False})
        self.assertEqual([frame['function'] for frame in values[0]['stacktrace']['frames']], ['_failing_job'])

    def test_failure_without_an_ingest_key_is_silent(self):
        monitorio.ingest_key = None
        with patch.object(ingest.logger, 'error') as error, patch('monitorio.capture._base_event') as build:
            with self.assertRaises(ValueError):
                _failing_job()
        error.assert_not_called()
        build.assert_not_called()

    def test_exception_captured_inside_the_job_is_sent_once(self):
        with self.assertRaises(ValueError):
            _job_that_reports_then_fails()
        self.assertEqual(self.only_event()['tags']['region'], 'us-east-1')

    def test_exception_crossing_two_jobs_is_sent_once_for_the_inner_job(self):
        with self.assertRaises(ValueError):
            _job_that_calls_a_failing_job()
        self.assertEqual(self.only_event()['tags']['cronitor.monitor'], 'capture-job-test')

    def test_capture_failure_never_replaces_the_job_error(self):
        with self.assertLogs('monitorio.capture', 'WARNING'):
            with self.assertRaises(_HostileError):
                _job_with_a_hostile_error()

    def test_capture_exceptions_false_sends_no_event(self):
        monitorio.capture_exceptions = False
        with self.assertRaises(ValueError):
            _failing_job()
        self.assertEqual(len(self._ping_calls('fail')), 1)
        self.assertEqual(self.flushed_events(), [])

    def test_decorator_capture_exceptions_overrides_module_default(self):
        with self.assertRaises(ValueError):
            _failing_job_no_capture()
        self.assertEqual(len(self._ping_calls('fail')), 1)
        self.assertEqual(self.flushed_events(), [])

        monitorio.capture_exceptions = False
        with self.assertRaises(ValueError):
            _failing_job_force_capture()
        self.assertEqual(self.only_event()['exception']['values'][0]['value'], 'force captured')

    def test_captures_inside_a_job_bind_to_the_run(self):
        monitorio.environment = 'production'
        self.assertEqual(_job_that_reports(), 'ok')
        series = str(self._ping_calls('run')[0].kwargs['series'])
        bound = {'cronitor.monitor': 'capture-job-test', 'cronitor.series': series}

        events = self.flushed_events()
        self.assertEqual(len(events), 3)
        message, handled, other = events
        self.assertEqual(message['tags'], bound)
        self.assertEqual(message['environment'], 'staging')
        self.assertEqual(handled['tags'], bound)
        self.assertEqual(handled['exception']['values'][0]['mechanism'], {'type': 'generic', 'handled': True})
        self.assertEqual(other['tags'], {'cronitor.monitor': 'someone-else'})
        self.assertEqual(other['environment'], 'production')

    def test_binding_ends_with_the_job(self):
        _successful_job()
        with self.assertRaises(ValueError):
            _failing_job()
        self.assertIsNone(monitorio.capture.current_job())
        monitorio.capture_message('after the job')
        self.assertEqual(self.flushed_events()[-1]['tags'], {})
