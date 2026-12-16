import json
import multiprocessing
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import monitorio
from monitorio import ingest
from monitorio._user_agent import USER_AGENT
from monitorio.tests.envelope_parser import FakeResponse, RecordingSend, parse_envelope
from monitorio.tests.local_server import LocalServer

FAKE_INGEST_KEY = 'ingest_key_1234'
ENVELOPE_DSN = 'https://%s@ingest.monitor.io/1' % FAKE_INGEST_KEY
FAKE_API_KEY = 'rest-api-key'
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RFC3339_UTC = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$')


def _event(event_id='a' * 32, **fields):
    event = {'event_id': event_id, 'level': 'error', 'platform': 'python'}
    event.update(fields)
    return event


def _exception_event(exceptions=10, frames=100, line='x' * 1000, extra=None, **fields):
    """An event with a chain of exceptions, each with frames carrying source context."""
    def frame(n):
        return {'filename': 'app.py', 'function': 'f%d' % n, 'lineno': n, 'context_line': line,
                'pre_context': ['p' * 100] * 5, 'post_context': ['q' * 100] * 5}
    values = [{'type': 'ValueError', 'value': 'v%d' % i, 'stacktrace': {'frames': [frame(n) for n in range(frames)]}}
              for i in range(exceptions)]
    return _event(exception={'values': values}, extra=dict(extra or {}), **fields)


class CredentialsTests(unittest.TestCase):

    def test_credentials_from_key(self):
        self.assertEqual(
            ingest.credentials_from_key('ing_abc123'),
            ('ing_abc123', 'https://ingest.monitor.io/e', 'https://ing_abc123@ingest.monitor.io/1'),
        )
        self.assertEqual(
            ingest.credentials_from_key('dev_key', 'http://localhost:9100'),
            ('dev_key', 'http://localhost:9100/e', 'http://dev_key@localhost:9100/1'),
        )

    def test_a_dsn_does_not_configure_capture(self):
        script = (
            'import monitorio\n'
            'print(hasattr(monitorio, "dsn"), monitorio.ingest.configured())\n'
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
        env['CRONITOR_DSN'] = 'https://env_key@cronitor.link/1'
        env['MONITORIO_DSN'] = 'https://env_key@ingest.monitor.io/1'
        out = subprocess.run([sys.executable, '-c', script], cwd=REPO_ROOT, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.decode().strip(), 'False False')

    def test_env_var_sets_ingest_key(self):
        script = 'import monitorio\nprint(monitorio.ingest_key)\n'
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
        env['MONITORIO_INGEST_KEY'] = '0123456789abcdef0123456789abcdef'
        out = subprocess.run([sys.executable, '-c', script], cwd=REPO_ROOT, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.decode().strip(), '0123456789abcdef0123456789abcdef')


class EnvelopeSerializationTests(unittest.TestCase):

    def test_serialize_envelope_layout(self):
        raw = ingest.serialize_envelope({'event_id': 'b' * 32}, [({'type': 'event'}, b'{"x":1}')])
        self.assertEqual(raw, b'{"event_id":"' + b'b' * 32 + b'"}\n{"type":"event","length":7}\n{"x":1}\n')

    def test_length_counts_bytes_not_characters(self):
        payload = json.dumps({'body': 'caf\u00e9 \u2603'}, ensure_ascii=False).encode('utf-8')
        raw = ingest.serialize_envelope({}, [({'type': 'event'}, payload)])
        _, items = parse_envelope(raw, compressed=False)
        self.assertEqual(items[0][0]['length'], len(payload))
        self.assertEqual(items[0][1]['body'], 'caf\u00e9 \u2603')

    def test_event_envelope(self):
        payload = ingest.json_bytes(_event())
        header, items = parse_envelope(ingest.event_envelope(payload, 'a' * 32, dsn=ENVELOPE_DSN), compressed=False)
        self.assertEqual(header['event_id'], 'a' * 32)
        self.assertEqual(header['dsn'], ENVELOPE_DSN)
        self.assertRegex(header['sent_at'], RFC3339_UTC)
        self.assertEqual(header['sdk'], {'name': 'monitorio-python', 'version': ingest.SDK_VERSION})
        self.assertEqual(len(items), 1)
        item_header, event = items[0]
        self.assertEqual(item_header, {'type': 'event', 'content_type': 'application/json', 'length': len(payload)})
        self.assertEqual(event['event_id'], 'a' * 32)

    def test_format_timestamp(self):
        from datetime import datetime, timezone
        stamp = datetime(2026, 10, 29, 20, 0, 0, 123456, tzinfo=timezone.utc)
        self.assertEqual(ingest.format_timestamp(stamp), '2026-10-29T20:00:00.123456Z')


class EventSizeTests(unittest.TestCase):
    """The server strips or drops what does not fit its 240 KiB queue message, so every Monitor.io SDK
    trims its events to 200 KB of event JSON."""

    def test_the_limit_is_200_kb_of_event_json(self):
        self.assertEqual(ingest.MAX_EVENT_BYTES, 200 * 1000)

    def setUp(self):
        self._saved_ingest_key = monitorio.ingest_key
        monitorio.ingest_key = FAKE_INGEST_KEY
        self.send = RecordingSend()
        self.transport = ingest.Transport(send=self.send)

    def tearDown(self):
        monitorio.ingest_key = self._saved_ingest_key

    def sent_event(self, event):
        self.assertTrue(self.transport.submit_event(event))
        self.assertTrue(self.transport.flush(5.0))
        item_header, payload = self.send.items('event')[0]
        self.assertLessEqual(item_header['length'], ingest.MAX_EVENT_BYTES)
        return payload

    def test_small_event_is_unchanged(self):
        event = _exception_event(exceptions=1, frames=5, extra={'rows': 3})
        self.assertEqual(self.sent_event(event), event)

    def test_source_context_is_dropped_first(self):
        event = _exception_event(line='x' * 50, extra={'rows': 3})
        self.assertGreater(len(ingest.json_bytes(event)), ingest.MAX_EVENT_BYTES)
        sent = self.sent_event(event)
        for value in sent['exception']['values']:
            frames = value['stacktrace']['frames']
            self.assertEqual(len(frames), 100)
            for frame in frames:
                self.assertNotIn('pre_context', frame)
                self.assertNotIn('post_context', frame)
                self.assertEqual(frame['context_line'], 'x' * 50)
        self.assertEqual(sent['extra'], {'rows': 3, '_trimmed': 'source context dropped: event over 200 KB'})

    def test_huge_extra_is_dropped(self):
        sent = self.sent_event(_event(message={'formatted': 'hi'}, extra={'blob': 'x' * 2000000, 'rows': 3}))
        self.assertEqual(sent['extra'], {'_trimmed': 'extra dropped: event over 200 KB'})
        self.assertEqual(sent['message'], {'formatted': 'hi'})

    def test_breadcrumbs_are_dropped_after_extra_and_before_any_frame(self):
        crumbs = {'values': [{'type': 'default', 'category': 'report', 'message': 'loaded report',
                              'data': {'rows': ['x' * 1000] * 300}}]}
        event = _exception_event(exceptions=1, frames=30, line='x' * 50, extra={'rows': 3}, breadcrumbs=crumbs,
                                 request={'url': 'http://shop.test/', 'data': {'note': 'n' * 100}})
        sent = self.sent_event(event)
        self.assertNotIn('breadcrumbs', sent)
        self.assertEqual(len(sent['exception']['values'][0]['stacktrace']['frames']), 30)
        self.assertEqual(sent['request'], event['request'])
        self.assertEqual(sent['extra'], {'_trimmed': 'source context dropped; extra dropped; breadcrumbs dropped: '
                                                     'event over 200 KB'})
        self.assertEqual(event['breadcrumbs'], crumbs)

    def test_request_body_is_dropped_after_breadcrumbs_and_before_any_frame(self):
        event = _exception_event(exceptions=1, frames=30, line='x' * 50,
                                 breadcrumbs={'values': [{'type': 'default', 'message': 'kept?'}]},
                                 request={'url': 'http://shop.test/', 'method': 'POST', 'data': {'essay': 'e' * 300000}})
        sent = self.sent_event(event)
        self.assertEqual(sent['request'], {'url': 'http://shop.test/', 'method': 'POST'})
        self.assertEqual(len(sent['exception']['values'][0]['stacktrace']['frames']), 30)
        self.assertEqual(sent['extra'], {'_trimmed': 'source context dropped; breadcrumbs dropped; request body dropped: '
                                                     'event over 200 KB'})
        self.assertIn('data', event['request'])

    def test_frames_are_cut_to_the_last_twenty_per_exception(self):
        event = _exception_event(line='x' * 800, extra={'rows': 3})
        sent = self.sent_event(event)
        values = sent['exception']['values']
        self.assertEqual(len(values), 10)
        for value in values:
            self.assertEqual([f['function'] for f in value['stacktrace']['frames']],
                             ['f%d' % n for n in range(80, 100)])
        self.assertEqual(sent['extra'], {'_trimmed': 'source context dropped; extra dropped; '
                                                     'frames cut to the last 20 per exception: event over 200 KB'})
        self.assertEqual(event['extra'], {'rows': 3})
        self.assertEqual(len(event['exception']['values'][0]['stacktrace']['frames']), 100)
        self.assertIn('pre_context', event['exception']['values'][0]['stacktrace']['frames'][0])


    def test_frames_are_cut_further_until_the_event_fits(self):
        # 10 exceptions x 20 frames x 1500 bytes is still over the limit: long paths or long lines do this
        event = _exception_event(line='x' * 1500)
        sent = self.sent_event(event)
        counts = {len(value['stacktrace']['frames']) for value in sent['exception']['values']}
        self.assertEqual(counts, {10})
        self.assertEqual(sent['exception']['values'][-1]['stacktrace']['frames'][-1]['function'], 'f99')
        self.assertEqual(sent['extra'], {'_trimmed': 'source context dropped; '
                                                     'frames cut to the last 10 per exception: event over 200 KB'})

    def test_trimming_ends_with_one_frame_per_exception(self):
        with patch('monitorio.ingest.MAX_EVENT_BYTES', 3000):
            sent = self.sent_event(_exception_event(line='x' * 100))
        self.assertEqual([len(value['stacktrace']['frames']) for value in sent['exception']['values']], [1] * 10)
        self.assertEqual(sent['extra'], {'_trimmed': 'source context dropped; '
                                                     'frames cut to the last 1 per exception: event over 3 KB'})


class VersionTests(unittest.TestCase):

    def test_sdk_version_matches_setup_py(self):
        with open(os.path.join(REPO_ROOT, 'setup.py')) as f:
            version = re.search(r"version='([^']+)'", f.read()).group(1)
        self.assertEqual(ingest.SDK_VERSION, version)
        self.assertEqual(version, '4.13.0')


class UrlTests(unittest.TestCase):

    def setUp(self):
        self._saved = monitorio.ingest_url

    def tearDown(self):
        monitorio.ingest_url = self._saved

    def test_default_ping_url(self):
        monitorio.ingest_url = ingest.DEFAULT_INGEST_URL
        monitor = monitorio.Monitor('my-job', api_key='abc')
        self.assertEqual(monitor._ping_api_url(), 'https://ingest.monitor.io/p/abc/my-job')

    def test_ingest_url_setting_moves_pings(self):
        monitorio.ingest_url = 'http://localhost:9100/'
        monitor = monitorio.Monitor('my-job', api_key='abc')
        self.assertEqual(monitor._ping_api_url(), 'http://localhost:9100/p/abc/my-job')

    def test_pings_and_envelopes_get_https_and_keep_a_path_prefix(self):
        for setting, base in (('eu.cronitor.link', 'https://eu.cronitor.link'),
                              (' https://proxy.example.com/monitorio/ ', 'https://proxy.example.com/monitorio')):
            monitorio.ingest_url = setting
            monitor = monitorio.Monitor('my-job', api_key='abc')
            self.assertEqual(monitor._ping_api_url(), base + '/p/abc/my-job')
            self.assertEqual(ingest.credentials_from_key('ing_abc123')[1], base + '/e')

    def test_env_var_sets_ingest_url(self):
        script = (
            'import monitorio\n'
            'print(monitorio.ingest_url)\n'
            'print(monitorio.Monitor("my-job", api_key="abc")._ping_api_url())\n'
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
        env['MONITORIO_INGEST_URL'] = 'http://localhost:9100'
        out = subprocess.run([sys.executable, '-c', script], cwd=REPO_ROOT, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.decode().split(), [
            'http://localhost:9100',
            'http://localhost:9100/p/abc/my-job',
        ])


class IngestTimeoutTests(unittest.TestCase):

    def setUp(self):
        self._saved = (monitorio.api_key, monitorio.ingest_key, monitorio.ingest_timeout)
        monitorio.api_key = FAKE_API_KEY
        monitorio.ingest_key = FAKE_INGEST_KEY

    def tearDown(self):
        monitorio.api_key, monitorio.ingest_key, monitorio.ingest_timeout = self._saved

    def sent_timeouts(self):
        """The timeouts given to one ping request and to one envelope post."""
        send = RecordingSend()
        transport = ingest.Transport(send=send)
        with patch('monitorio.Monitor._req.get') as get:
            monitorio.Monitor('my-job').ping(state='run')
        transport.submit_event(_event())
        self.assertTrue(transport.flush(2.0))
        return get.call_args.kwargs['timeout'], send.calls[0].timeout

    def test_pings_and_envelopes_use_ingest_timeout(self):
        self.assertEqual(self.sent_timeouts(), (5, 5))
        monitorio.ingest_timeout = 2.5
        self.assertEqual(self.sent_timeouts(), (2.5, 2.5))

    def test_a_value_that_is_not_a_positive_number_falls_back_to_five_seconds(self):
        for bad in (None, '', 'soon', 0, -1, 'nan', 'inf', [3]):
            monitorio.ingest_timeout = bad
            self.assertEqual(self.sent_timeouts(), (5, 5), bad)

    def test_env_var_sets_ingest_timeout(self):
        script = 'import monitorio\nprint(monitorio.ingest_timeout)\n'
        for value, expected in (('2.5', '2.5'), ('soon', '5')):
            env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
            env['MONITORIO_INGEST_TIMEOUT'] = value
            out = subprocess.run([sys.executable, '-c', script], cwd=REPO_ROOT, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout.decode().strip(), expected)


class TransportTests(unittest.TestCase):

    def setUp(self):
        self._saved_key = monitorio.api_key
        self._saved_ingest_key = monitorio.ingest_key
        self._saved_url = monitorio.ingest_url
        monitorio.api_key = FAKE_API_KEY
        monitorio.ingest_key = FAKE_INGEST_KEY
        monitorio.ingest_url = ingest.DEFAULT_INGEST_URL
        self.send = RecordingSend()
        self.transport = ingest.Transport(send=self.send)

    def tearDown(self):
        self.transport.flush(1.0)
        monitorio.api_key = self._saved_key
        monitorio.ingest_key = self._saved_ingest_key
        monitorio.ingest_url = self._saved_url

    def test_event_is_sent_gzipped_with_headers(self):
        self.assertTrue(self.transport.submit_event(_event()))
        self.assertTrue(self.transport.flush(2.0))
        self.assertEqual(len(self.send.calls), 1)
        call = self.send.calls[0]
        self.assertEqual(call.url, 'https://ingest.monitor.io/e')
        self.assertEqual(call.timeout, 5)
        self.assertEqual(call.headers, {
            'Content-Type': 'application/x-sentry-envelope',
            'Content-Encoding': 'gzip',
            'User-Agent': USER_AGENT,
            'X-Sentry-Auth': 'Sentry sentry_key=%s, sentry_version=7, sentry_client=monitorio-python/%s'
                             % (FAKE_INGEST_KEY, ingest.SDK_VERSION),
        })
        self.assertEqual(call.data[:2], b'\x1f\x8b')
        header, items = parse_envelope(call.data)
        self.assertEqual(header['event_id'], 'a' * 32)
        self.assertEqual(header['dsn'], ENVELOPE_DSN)
        self.assertEqual(items[0][0]['type'], 'event')

    def test_one_envelope_per_event(self):
        self.transport.submit_event(_event('1' * 32))
        self.transport.submit_event(_event('2' * 32))
        self.transport.flush(2.0)
        self.assertEqual([h['event_id'] for h, _ in self.send.envelopes()], ['1' * 32, '2' * 32])
        for _, items in self.send.envelopes():
            self.assertEqual(len(items), 1)

    def test_ingest_key_and_url_are_taken_at_submit_time(self):
        monitorio.ingest_key = 'other_key'
        self.transport.submit_event(_event())
        monitorio.ingest_key = 'local_key'
        monitorio.ingest_url = 'http://localhost:9100'
        self.transport.submit_event(_event())
        self.transport.flush(2.0)
        self.assertIn('sentry_key=other_key,', self.send.calls[0].headers['X-Sentry-Auth'])
        self.assertEqual(self.send.calls[0].url, 'https://ingest.monitor.io/e')
        self.assertIn('sentry_key=local_key,', self.send.calls[1].headers['X-Sentry-Auth'])
        self.assertEqual(self.send.calls[1].url, 'http://localhost:9100/e')

    def test_no_ingest_key_sends_nothing_and_does_not_fall_back_to_api_key(self):
        monitorio.ingest_key = None
        monitorio.api_key = FAKE_API_KEY
        with self.assertLogs('monitorio.ingest', 'ERROR') as logs:
            for _ in range(3):
                self.assertFalse(self.transport.submit_event(_event()))
        self.assertEqual(len(logs.output), 1)
        self.transport.flush(1.0)
        self.assertEqual(self.send.calls, [])

    def test_dsn_as_ingest_key_sends_nothing_and_is_reported_once(self):
        monitorio.ingest_key = 'https://%s@ingest.monitor.io/1' % FAKE_INGEST_KEY
        with self.assertLogs('monitorio.ingest', 'ERROR') as logs:
            for _ in range(3):
                self.assertFalse(self.transport.submit_event(_event()))
        self.assertEqual(len(logs.output), 1)
        self.assertIn('monitorio.ingest_key', logs.output[0])
        self.assertNotIn('DSN', logs.output[0])
        self.transport.flush(1.0)
        self.assertEqual(self.send.calls, [])

    def test_lone_surrogates_do_not_break_encoding(self):
        self.transport.submit_event(_event(message={'formatted': 'bad \udcff byte'}))
        self.transport.flush(2.0)
        self.assertEqual(len(self.send.calls), 1)
        self.assertEqual(self.send.events()[0]['message']['formatted'], 'bad ? byte')

    def test_send_exception_is_swallowed_and_logged(self):
        self.send.raises = ConnectionError('network down')
        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            self.assertTrue(self.transport.submit_event(_event()))
            self.assertTrue(self.transport.flush(2.0))
        self.assertIn('network down', '\n'.join(logs.output))
        self.send.raises = None
        self.transport.submit_event(_event('c' * 32))
        self.transport.flush(2.0)
        self.assertEqual(len(self.send.calls), 2)

    def test_failed_sends_are_logged_once_until_a_send_succeeds(self):
        def send_events(count):
            for _ in range(count):
                self.transport.submit_event(_event())
            self.assertTrue(self.transport.flush(2.0))

        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            self.send.raises = ConnectionError('network down')
            send_events(2)
            self.send.raises = None
            self.send.responses = [FakeResponse(503)]
            send_events(1)
            self.assertEqual(len(logs.output), 1, logs.output)
            self.assertIn('network down', logs.output[0])

            send_events(1)
            self.send.responses = [FakeResponse(503), FakeResponse(503)]
            send_events(2)
        self.assertEqual(len(logs.output), 2, logs.output)
        self.assertIn('503', logs.output[1])
        self.assertEqual(len(self.send.calls), 6)

    def test_error_status_is_logged(self):
        self.send.responses = [FakeResponse(500)]
        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            self.transport.submit_event(_event())
            self.transport.flush(2.0)
        self.assertIn('500', '\n'.join(logs.output))

    def test_rejected_ingest_key_is_reported_once(self):
        self.send.responses = [FakeResponse(403), FakeResponse(403)]
        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            self.transport.submit_event(_event('1' * 32))
            self.transport.submit_event(_event('2' * 32))
            self.transport.flush(2.0)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('ingest_key', logs.output[0])

    def rate_limit_left(self):
        return self.transport._rate_limited_until - time.monotonic()

    def test_429_drops_envelopes_until_retry_after_without_waiting(self):
        self.send.responses = [FakeResponse(429, {'Retry-After': '7'})]
        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            self.transport.submit_event(_event('1' * 32))
            self.assertTrue(self.transport.flush(2.0))
            self.assertAlmostEqual(self.rate_limit_left(), 7, delta=1)
            self.transport.submit_event(_event('2' * 32))
            self.transport.submit_event(_event('3' * 32))
            self.assertTrue(self.transport.flush(2.0))
        self.assertEqual(len(self.send.calls), 1)
        self.assertEqual(self.transport.dropped, 2)
        self.assertEqual(len(logs.output), 2, logs.output)
        self.assertIn('rate limited', logs.output[1])

        self.transport._rate_limited_until = time.monotonic() - 1
        self.transport.submit_event(_event('4' * 32))
        self.assertTrue(self.transport.flush(2.0))
        self.assertEqual([h['event_id'] for h, _ in self.send.envelopes()], ['1' * 32, '4' * 32])

    def test_drops_are_logged_once_per_limit_window(self):
        self.send.responses = [FakeResponse(429, {'Retry-After': '5'}), FakeResponse(429, {'Retry-After': '5'})]
        with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
            for _ in range(2):
                self.transport.submit_event(_event('1' * 32))
                self.transport.flush(2.0)
                self.transport.submit_event(_event('2' * 32))
                self.transport.submit_event(_event('3' * 32))
                self.transport.flush(2.0)
                self.transport._rate_limited_until = time.monotonic() - 1
        self.assertEqual(len(self.send.calls), 2)
        self.assertEqual(self.transport.dropped, 4)
        self.assertEqual(len(logs.output), 4, logs.output)

    def test_sentry_rate_limits_header_wins_over_retry_after(self):
        self.send.responses = [FakeResponse(429, {'Retry-After': '30',
                                                  'X-Sentry-Rate-Limits': '5:error;default:organization, 50:transaction'})]
        with self.assertLogs('monitorio.ingest', 'WARNING'):
            self.transport.submit_event(_event('1' * 32))
            self.transport.flush(2.0)
        self.assertAlmostEqual(self.rate_limit_left(), 5, delta=1)

    def test_retry_after_parsing(self):
        def retry_after(headers):
            return ingest._retry_after(FakeResponse(429, headers))

        self.assertEqual(retry_after({'X-Sentry-Rate-Limits': '12::organization', 'Retry-After': '30'}), 12)
        self.assertEqual(retry_after({'X-Sentry-Rate-Limits': 'garbage', 'Retry-After': '30'}), 30)
        self.assertEqual(retry_after({'X-Sentry-Rate-Limits': '3600:error'}), 60)
        self.assertEqual(retry_after({'Retry-After': '7'}), 7)
        self.assertEqual(retry_after({'Retry-After': '3600'}), 60)
        self.assertEqual(retry_after({'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT'}), 60)
        self.assertEqual(retry_after({'Retry-After': 'nan'}), 60)
        self.assertEqual(retry_after({}), 60)

    def test_429_retry_after_is_capped_at_60_seconds(self):
        self.send.responses = [FakeResponse(429, {'Retry-After': '3600'})]
        with self.assertLogs('monitorio.ingest', 'WARNING'):
            self.transport.submit_event(_event('1' * 32))
            self.transport.flush(2.0)
        self.assertLessEqual(self.rate_limit_left(), 60)
        self.assertGreater(self.rate_limit_left(), 58)

    def test_429_without_retry_after_waits_60_seconds(self):
        self.send.responses = [FakeResponse(429)]
        with self.assertLogs('monitorio.ingest', 'WARNING'):
            self.transport.submit_event(_event('1' * 32))
            self.transport.flush(2.0)
        self.assertGreater(self.rate_limit_left(), 58)

    def test_full_queue_drops_and_counts(self):
        release = threading.Event()
        started = threading.Event()

        def blocking_send(url, data, headers, timeout):
            started.set()
            release.wait(5)
            return FakeResponse(200)

        transport = ingest.Transport(send=blocking_send, maxsize=2)
        transport.submit_event(_event('0' * 32))
        self.assertTrue(started.wait(2))
        results = [transport.submit_event(_event(str(i) * 32)) for i in range(1, 6)]
        self.assertEqual(results, [True, True, False, False, False])
        self.assertEqual(transport.dropped, 3)
        release.set()
        self.assertTrue(transport.flush(2.0))

    def test_flush_without_activity_returns_immediately(self):
        transport = ingest.Transport(send=self.send)
        self.assertTrue(transport.flush(0.1))
        self.assertEqual(self.send.calls, [])

    def test_new_worker_after_fork(self):
        self.transport.submit_event(_event('1' * 32))
        self.transport.flush(2.0)
        first_thread = self.transport._thread
        with patch('os.getpid', return_value=os.getpid() + 100000):
            self.transport.submit_event(_event('2' * 32))
            self.assertTrue(self.transport.flush(2.0))
            self.assertIsNot(self.transport._thread, first_thread)
        self.assertEqual(len(self.send.calls), 2)

    def test_forked_child_does_not_reuse_the_parents_session(self):
        self.transport.submit_event(_event('1' * 32))
        self.transport.flush(2.0)
        first_thread, first_queue = self.transport._thread, self.transport._queue
        parent_session = object()
        self.transport._session = parent_session
        self.transport._rate_limited_until = time.monotonic() + 30
        self.transport._pid = os.getpid() + 100000
        self.transport._ensure_worker()
        self.assertIsNone(self.transport._session)
        self.assertEqual(self.transport._rate_limited_until, 0.0)
        self.assertIsNot(self.transport._queue, first_queue)
        self.assertIsNot(self.transport._thread, first_thread)
        self.assertTrue(self.transport._thread.is_alive())
        self.assertEqual(self.transport._pid, os.getpid())


class ModuleTransportTests(unittest.TestCase):

    def test_set_transport_returns_previous(self):
        replacement = ingest.Transport(send=RecordingSend())
        previous = ingest.set_transport(replacement)
        try:
            self.assertIs(ingest.get_transport(), replacement)
        finally:
            ingest.set_transport(previous)
        self.assertIs(ingest.get_transport(), previous)

    def test_flush_at_exit(self):
        script = (
            'import sys, gzip\n'
            'import monitorio\n'
            'from monitorio import ingest\n'
            'class R(object):\n'
            '    status_code = 200\n'
            '    headers = {}\n'
            'def send(url, data, headers, timeout):\n'
            '    sys.stdout.write("SENT %d\\n" % gzip.decompress(data).count(b"\\n"))\n'
            '    sys.stdout.flush()\n'
            '    return R()\n'
            'ingest.set_transport(ingest.Transport(send=send))\n'
            'monitorio.ingest_key = "k"\n'
            'ingest.submit_event({"event_id": "a" * 32, "level": "info", "message": {"formatted": "bye"}})\n'
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
        out = subprocess.run([sys.executable, '-c', script], cwd=REPO_ROOT, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.decode().strip(), 'SENT 3')


class LocalCollectorTests(unittest.TestCase):
    """The default requests-based send path against a loopback HTTP server."""

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received = self.received = []
        statuses = self.statuses = []

        class Handler(BaseHTTPRequestHandler):
            def _record(self):
                length = int(self.headers.get('Content-Length') or 0)
                received.append((self.command, self.path, dict(self.headers), self.rfile.read(length)))
                status, headers = statuses.pop(0) if statuses else (200, {})
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

            do_GET = do_POST = _record

            def log_message(self, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._saved = (monitorio.api_key, monitorio.ingest_key, monitorio.ingest_url)
        monitorio.api_key = FAKE_API_KEY
        monitorio.ingest_key = FAKE_INGEST_KEY
        monitorio.ingest_url = 'http://127.0.0.1:%d' % self.server.server_port
        no_proxy = '127.0.0.1,' + os.environ.get('NO_PROXY', os.environ.get('no_proxy', ''))
        env = patch.dict(os.environ, {'NO_PROXY': no_proxy, 'no_proxy': no_proxy})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        monitorio.api_key, monitorio.ingest_key, monitorio.ingest_url = self._saved

    def test_envelopes_and_pings_use_ingest_url(self):
        transport = ingest.Transport()
        self.statuses.extend([(200, {}), (429, {'Retry-After': '30', 'X-Sentry-Rate-Limits': '3:error:organization'}),
                              (200, {})])
        with self.assertLogs('monitorio.ingest', 'WARNING'):
            transport.submit_event(_event('1' * 32))
            transport.submit_event(_event('2' * 32))
            self.assertTrue(transport.flush(5.0))
            self.assertAlmostEqual(transport._rate_limited_until - time.monotonic(), 3, delta=1)
            transport.submit_event(_event('3' * 32))
            self.assertTrue(transport.flush(5.0))
        self.assertEqual(transport.dropped, 1)
        transport._rate_limited_until = time.monotonic() - 1
        transport.submit_event(_event('4' * 32))
        self.assertTrue(transport.flush(5.0))

        self.assertEqual(len(self.received), 3)
        method, path, headers, body = self.received[0]
        self.assertEqual((method, path), ('POST', '/e'))
        self.assertEqual(headers['Content-Type'], 'application/x-sentry-envelope')
        self.assertEqual(headers['Content-Encoding'], 'gzip')
        self.assertEqual(headers['User-Agent'], USER_AGENT)
        self.assertTrue(headers['X-Sentry-Auth'].startswith('Sentry sentry_key=%s, sentry_version=7,' % FAKE_INGEST_KEY))
        header, items = parse_envelope(body)
        self.assertEqual(header['event_id'], '1' * 32)
        self.assertEqual(parse_envelope(self.received[2][3])[0]['event_id'], '4' * 32)

        monitorio.Monitor('local-job').ping(state='run')
        method, path, _, _ = self.received[3]
        self.assertEqual(method, 'GET')
        self.assertTrue(path.startswith('/p/%s/local-job?' % FAKE_API_KEY), path)

    def test_a_redirect_is_not_followed_and_is_logged_as_a_failed_send_without_the_key(self):
        transport = ingest.Transport()
        with LocalServer() as other_host:
            for status in (301, 302, 303, 307, 308):
                self.statuses.append((status, {'Location': other_host.url + '/moved-%d?to=elsewhere' % status}))
            with self.assertLogs('monitorio.ingest', 'WARNING') as logs:
                for number in range(5):
                    transport.submit_event(_event('%032d' % number))
                self.assertTrue(transport.flush(5.0))
            # the ingest key and the event went to the configured host only
            self.assertEqual(other_host.requests, [])
        self.assertEqual([(method, path) for method, path, _, _ in self.received], [('POST', '/e')] * 5)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('HTTP 301', logs.output[0])
        self.assertIn('redirect', logs.output[0])
        for secret in (FAKE_INGEST_KEY, 'moved-301', 'elsewhere'):
            self.assertNotIn(secret, logs.output[0])
        # a later send that succeeds is a success again, and the next failure is logged again
        transport.submit_event(_event('6' * 32))
        self.assertTrue(transport.flush(5.0))
        self.assertFalse(transport._reported_send_failure)

    @unittest.skipUnless(hasattr(os, 'fork'), 'needs os.fork')
    def test_event_from_a_multiprocessing_child_is_sent_before_the_child_exits(self):
        previous = ingest.set_transport(ingest.Transport())
        self.addCleanup(ingest.set_transport, previous)
        child = multiprocessing.get_context('fork').Process(target=ingest.submit_event, args=(_event('5' * 32),))
        child.start()
        child.join(10)
        self.assertEqual(child.exitcode, 0)
        self.assertEqual([path for _, path, _, _ in self.received], ['/e'])
