import os
import unittest
from unittest.mock import patch, ANY, call
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import monitorio
from monitorio._user_agent import USER_AGENT
from monitorio.tests.local_server import LocalServer

FAKE_KEY = 'd3x0c1'
FAKE_API_KEY = 'ping-api-key'

class MonitorPingTests(unittest.TestCase):

    def setUp(self):
        monitorio.api_key = FAKE_API_KEY

    def test_endpoints(self):
        # a real HTTP round trip for every state, against a server on this machine
        with LocalServer() as server, patch.object(monitorio, 'ingest_url', server.url):
            monitor = monitorio.Monitor(key=FAKE_KEY)

            self.assertTrue(monitor.ping())

            states = ['run', 'complete', 'fail', 'ok']
            for state in states:
                self.assertTrue(monitor.ping(state=state))

        urls = [urlsplit(request.path) for request in server.requests]
        self.assertEqual([url.path for url in urls], ['/p/%s/%s' % (FAKE_API_KEY, FAKE_KEY)] * 5)
        self.assertEqual([parse_qs(url.query).get('state') for url in urls], [None] + [[state] for state in states])
        self.assertEqual({request.method for request in server.requests}, {'GET'})

    @patch('monitorio.Monitor._req.get')
    def test_with_all_params(self, ping):

        monitor = monitorio.Monitor(FAKE_KEY, env='staging')

        params = {
            'state': 'run',
            'host': 'foo',
            'message': 'test message',
            'series': 'abc',
            'metrics': {
                'duration': 100,
                'count': 5,
                'error_count':2
            }
        }

        monitor.ping(**params)
        del params['metrics']
        params['metric'] = [ANY, ANY, ANY,]
        params['env'] = monitor.env
        params['stamp'] = ANY

        ping.assert_called_once_with(
            headers={
                'User-Agent': USER_AGENT,
            },
            params=params,
            timeout=5,
            url='https://ingest.monitor.io/p/{}/{}'.format(FAKE_API_KEY, FAKE_KEY))


    def test_a_ping_is_sent_with_the_ingest_key_only_when_no_api_key_is_set(self):
        with patch.object(monitorio, 'ingest_key', ' Ingest-Key-1234 '), patch('monitorio.Monitor._req.get') as ping:
            monitorio.Monitor(FAKE_KEY).ping()
            with patch.object(monitorio, 'api_key', None):
                monitorio.Monitor(FAKE_KEY).ping()
        self.assertEqual([sent.kwargs['url'] for sent in ping.call_args_list],
                         ['https://ingest.monitor.io/p/%s/%s' % (key, FAKE_KEY) for key in (FAKE_API_KEY, 'Ingest-Key-1234')])

    def test_convert_metrics_hash(self):
        monitor = monitorio.Monitor(FAKE_KEY)
        clean = monitor._clean_params({ 'metrics': {
            'duration': 100,
            'count': 500,
            'error_count': 20
        }})
        self.assertListEqual(sorted(clean['metric']), sorted(['count:500', 'duration:100', 'error_count:20' ]))


class PingDecoratorTests(unittest.TestCase):

    def setUp(self):
        monitorio.api_key = FAKE_API_KEY
        # the decorator also captures exceptions; keep them off the network
        self._transport = monitorio.ingest.set_transport(monitorio.ingest.Transport(send=MagicMock()))

    def tearDown(self):
        monitorio.ingest.set_transport(self._transport)

    @patch('monitorio.Monitor.ping')
    def test_ping_wraps_function_success(self, mocked_ping):
        calls = [call(state='run', series=ANY), call(state='complete', series=ANY, metrics={'duration': ANY}, message=ANY)]
        self.function_call()
        mocked_ping.assert_has_calls(calls)

    @patch('monitorio.Monitor.ping')
    def test_ping_wraps_function_raises_exception(self, mocked_ping):
        calls = [call(state='run', series=ANY), call(state='fail', series=ANY, metrics={'duration': ANY}, message=ANY)]
        self.assertRaises(Exception, lambda: self.error_function_call())
        mocked_ping.assert_has_calls(calls)


    @patch('monitorio.Monitor.ping')
    @patch('monitorio.Monitor.__init__')
    def test_ping_with_non_default_env(self, mocked_monitor, mocked_ping):
        mocked_monitor.return_value = None
        self.staging_env_function_call()
        mocked_monitor.assert_has_calls([call('ping-decorator-test', env='staging')])

    @monitorio.job('ping-decorator-test')
    def function_call(self):
        return

    @monitorio.job('ping-decorator-test')
    def error_function_call(self):
        raise Exception

    @monitorio.job('ping-decorator-test', env='staging')
    def staging_env_function_call(self):
        return





SECRET_TEXT = ('refund of ada@example.test from 203.0.113.9 failed: token=tok-12345 with Bearer abcdefgh12345678 '
               'at https://ada:hunter2@pay.test/refund?code=c-1&page=2')
SCRUBBED_TEXT = ('refund of ada@example.test from 203.0.113.9 failed: token=[Filtered] with [Filtered] '
                 'at https://[Filtered]@pay.test/refund?code=[Filtered]&page=2')


class PingMessageTests(unittest.TestCase):
    """The message of a ping is often the text of an exception or what a job returned: credentials in it
    are replaced as in the text of an event. An e-mail or IP address in it is sent as it is."""

    def setUp(self):
        monitorio.api_key = FAKE_API_KEY
        self._transport = monitorio.ingest.set_transport(monitorio.ingest.Transport(send=MagicMock()))

    def tearDown(self):
        monitorio.ingest.set_transport(self._transport)

    def messages(self, server):
        """The message of each ping the local server got, by state."""
        queries = [parse_qs(urlsplit(request.path).query) for request in server.requests]
        return [(query['state'][0], query.get('message', [None])[0]) for query in queries]

    def test_the_exception_text_of_a_failed_job_is_sent_without_credentials(self):
        @monitorio.job('refunds')
        def refund():
            raise ValueError(SECRET_TEXT)

        with LocalServer() as server, patch.object(monitorio, 'ingest_url', server.url):
            self.assertRaises(ValueError, refund)
        self.assertEqual(self.messages(server), [('run', None), ('fail', SCRUBBED_TEXT)])
        for secret in ('tok-12345', 'abcdefgh12345678', 'hunter2', 'c-1'):
            self.assertEqual([request.path for request in server.requests if secret in request.path], [])

    def test_the_return_value_of_a_job_is_sent_without_credentials(self):
        @monitorio.job('refunds')
        def refund():
            return {'note': SECRET_TEXT, 'rows': 3}

        with LocalServer() as server, patch.object(monitorio, 'ingest_url', server.url):
            self.assertEqual(refund()['rows'], 3)           # the job itself returns what it returned
        (_, run), (state, message) = self.messages(server)
        self.assertEqual((run, state), (None, 'complete'))
        self.assertEqual(message, "{'note': '%s', 'rows': 3}" % SCRUBBED_TEXT)
        for secret in ('tok-12345', 'abcdefgh12345678', 'hunter2', 'c-1'):
            self.assertNotIn(secret, message)

    def test_a_message_the_application_passes_itself_takes_the_same_path(self):
        with LocalServer() as server, patch.object(monitorio, 'ingest_url', server.url):
            monitor = monitorio.Monitor(FAKE_KEY)
            monitor.ping(state='fail', message=SECRET_TEXT)
            monitor.ping(state='fail', message=ValueError(SECRET_TEXT))     # sent as its text
            monitor.ping(state='ok', message='imported 3 rows for ada@example.test')
            monitor.ping(state='ok', message=17)
            monitor.ping(state='ok')
        self.assertEqual(self.messages(server), [
            ('fail', SCRUBBED_TEXT), ('fail', SCRUBBED_TEXT), ('ok', 'imported 3 rows for ada@example.test'),
            ('ok', '17'), ('ok', None)])

    def test_a_message_that_is_not_text_is_left_as_it_is(self):
        monitor = monitorio.Monitor(FAKE_KEY)
        for message in (None, 17, 2.5, True, b'token=tok-12345', ['a', 'b']):
            self.assertIs(monitor._clean_params({'message': message})['message'], message)
