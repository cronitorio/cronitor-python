import os
import unittest
from unittest.mock import patch, ANY, call
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import cronitor
from cronitor.tests.local_server import LocalServer

FAKE_KEY = 'd3x0c1'
FAKE_API_KEY = 'ping-api-key'

class MonitorPingTests(unittest.TestCase):

    def setUp(self):
        cronitor.api_key = FAKE_API_KEY

    def test_endpoints(self):
        # a real HTTP round trip for every state, against a server on this machine
        with LocalServer() as server, patch.object(cronitor, 'ingest_url', server.url):
            monitor = cronitor.Monitor(key=FAKE_KEY)

            self.assertTrue(monitor.ping())

            states = ['run', 'complete', 'fail', 'ok']
            for state in states:
                self.assertTrue(monitor.ping(state=state))

        urls = [urlsplit(request.path) for request in server.requests]
        self.assertEqual([url.path for url in urls], ['/p/%s/%s' % (FAKE_API_KEY, FAKE_KEY)] * 5)
        self.assertEqual([parse_qs(url.query).get('state') for url in urls], [None] + [[state] for state in states])
        self.assertEqual({request.method for request in server.requests}, {'GET'})

    @patch('cronitor.Monitor._req.get')
    def test_with_all_params(self, ping):

        monitor = cronitor.Monitor(FAKE_KEY, env='staging')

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
                'User-Agent': 'cronitor-python',
            },
            params=params,
            timeout=5,
            url='https://cronitor.link/p/{}/{}'.format(FAKE_API_KEY, FAKE_KEY))


    def test_convert_metrics_hash(self):
        monitor = cronitor.Monitor(FAKE_KEY)
        clean = monitor._clean_params({ 'metrics': {
            'duration': 100,
            'count': 500,
            'error_count': 20
        }})
        self.assertListEqual(sorted(clean['metric']), sorted(['count:500', 'duration:100', 'error_count:20' ]))


class PingDecoratorTests(unittest.TestCase):

    def setUp(self):
        cronitor.api_key = FAKE_API_KEY
        # the decorator also captures exceptions; keep them off the network
        self._transport = cronitor.ingest.set_transport(cronitor.ingest.Transport(send=MagicMock()))

    def tearDown(self):
        cronitor.ingest.set_transport(self._transport)

    @patch('cronitor.Monitor.ping')
    def test_ping_wraps_function_success(self, mocked_ping):
        calls = [call(state='run', series=ANY), call(state='complete', series=ANY, metrics={'duration': ANY}, message=ANY)]
        self.function_call()
        mocked_ping.assert_has_calls(calls)

    @patch('cronitor.Monitor.ping')
    def test_ping_wraps_function_raises_exception(self, mocked_ping):
        calls = [call(state='run', series=ANY), call(state='fail', series=ANY, metrics={'duration': ANY}, message=ANY)]
        self.assertRaises(Exception, lambda: self.error_function_call())
        mocked_ping.assert_has_calls(calls)


    @patch('cronitor.Monitor.ping')
    @patch('cronitor.Monitor.__init__')
    def test_ping_with_non_default_env(self, mocked_monitor, mocked_ping):
        mocked_monitor.return_value = None
        self.staging_env_function_call()
        mocked_monitor.assert_has_calls([call('ping-decorator-test', env='staging')])

    @cronitor.job('ping-decorator-test')
    def function_call(self):
        return

    @cronitor.job('ping-decorator-test')
    def error_function_call(self):
        raise Exception

    @cronitor.job('ping-decorator-test', env='staging')
    def staging_env_function_call(self):
        return




