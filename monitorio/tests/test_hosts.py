import socket
import unittest
from unittest.mock import patch

import requests

import monitorio
from monitorio import hosts, ingest
from monitorio.tests.envelope_parser import FakeResponse

US, LEGACY_US, LAST_US = 'https://ingest.monitor.io', 'https://cronitor.link', 'https://monitor.io'
EU, LEGACY_EU = 'https://eu.ingest.monitor.io', 'https://eu.cronitor.link'


class HostWalkTests(unittest.TestCase):
    """Which hosts a ping and an error event are sent to, and in what order, when hosts give no response."""

    def setUp(self):
        saved = (monitorio.api_key, monitorio.ingest_key, monitorio.ingest_url, hosts._answered)
        self.addCleanup(self.restore, *saved)
        monitorio.api_key = 'ping-api-key'
        monitorio.ingest_key = 'ingest_key_1234'
        monitorio.ingest_url = ingest.DEFAULT_INGEST_URL
        hosts._answered = (None, 0.0)
        self.down = set()
        self.status = 200
        self.sent = []

    def restore(self, api_key, ingest_key, ingest_url, answered):
        monitorio.api_key, monitorio.ingest_key, monitorio.ingest_url = api_key, ingest_key, ingest_url
        hosts._answered = answered

    def answer(self, url, **request):
        """What a host does with a request: no response from a host in ``self.down``, else ``self.status``."""
        host, path = url.rsplit('/p/' if '/p/' in url else '/e', 1)
        self.sent.append((host, dict(request, path=path)))
        if host in self.down:
            raise requests.exceptions.ConnectionError('connection refused')
        return FakeResponse(self.status)

    def ping(self):
        """The hosts one ping was sent to, in order. Each of them got the same request."""
        self.sent = []
        try:
            with patch('monitorio.Monitor._req.get', side_effect=self.answer):
                response = monitorio.Monitor('nightly-import').ping(state='run')
            self.assertEqual(response.status_code, self.status)
        finally:
            for _, request in self.sent:
                self.assertEqual(request, self.sent[0][1])
        return [host for host, _ in self.sent]

    def event(self):
        """The hosts one error event was sent to, in order. Each of them got the same request."""
        self.sent = []
        transport = ingest.Transport(send=lambda url, data, headers, timeout: self.answer(
            url, data=data, headers=headers, timeout=timeout))
        transport.submit_event({'event_id': 'a' * 32, 'level': 'error'})
        self.assertTrue(transport.flush(2.0))
        for _, request in self.sent:
            self.assertEqual(request, self.sent[0][1])
        return [host for host, _ in self.sent]

    def test_a_ping_goes_to_the_next_host_when_one_gives_no_response_and_not_after_an_http_error(self):
        self.status = 503
        self.assertEqual(self.ping(), [US])
        self.down = {US, LEGACY_US}
        self.assertEqual(self.ping(), [US, LEGACY_US, LAST_US])

    def test_an_eu_ingest_url_never_sends_to_a_us_host(self):
        self.down = {US, LEGACY_US, LAST_US, EU, LEGACY_EU}
        for setting in (EU, 'EU.cronitor.link/'):
            monitorio.ingest_url = setting
            self.assertRaises(requests.exceptions.ConnectionError, self.ping)
            self.assertEqual([host for host, _ in self.sent], [EU, LEGACY_EU])
            with self.assertLogs('monitorio.ingest', 'WARNING'):
                self.assertEqual(self.event(), [EU, LEGACY_EU])

    def test_a_custom_ingest_url_is_the_only_host(self):
        for custom in ('https://proxy.example.com/monitorio', LAST_US, 'https://cronitor.io'):
            monitorio.ingest_url = custom
            self.down = {custom}
            self.assertRaises(requests.exceptions.ConnectionError, self.ping)
            self.assertEqual([host for host, _ in self.sent], [custom])

    def test_requests_start_at_the_fallback_host_that_answered_for_five_minutes(self):
        self.down = {US}
        self.assertEqual(self.ping(), [US, LEGACY_US])
        self.down = set()
        self.assertEqual(self.ping(), [LEGACY_US])
        self.assertEqual(self.event(), [LEGACY_US])
        self.down = {LEGACY_US, US}
        self.assertEqual(self.ping(), [LEGACY_US, US, LAST_US])
        self.down = {LAST_US}
        self.assertEqual(self.ping(), [LAST_US, US])
        self.assertEqual(self.ping(), [US])

        self.down = {US}
        self.assertEqual(self.ping(), [US, LEGACY_US])
        answered, at = hosts._answered
        self.assertEqual(self.ping(), [LEGACY_US])
        self.assertEqual(hosts._answered, (answered, at))
        hosts._answered = (answered, at - hosts.REMEMBER_SECONDS)
        self.assertEqual(self.ping(), [US, LEGACY_US])

    def test_an_error_event_goes_through_the_same_hosts_as_a_ping(self):
        self.down = {US, LEGACY_US}
        self.assertEqual(self.event(), [US, LEGACY_US, LAST_US])

    def test_every_host_is_tried_once_when_none_gives_a_response(self):
        resolved = []

        def resolve(host, port, *args, **kwargs):
            resolved.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('127.0.0.1', 9))]

        with patch.dict('os.environ', {'NO_PROXY': '*', 'no_proxy': '*'}), \
                patch('socket.getaddrinfo', resolve), \
                patch.object(socket.socket, 'connect', side_effect=ConnectionRefusedError('refused')):
            with self.assertRaises(requests.exceptions.ConnectionError):
                monitorio.Monitor('nightly-import').ping(state='run')
            transport = ingest.Transport()
            with self.assertLogs('monitorio.ingest', 'WARNING'):
                transport.submit_event({'event_id': 'a' * 32, 'level': 'error'})
                self.assertTrue(transport.flush(5.0))
        self.assertEqual(resolved, ['ingest.monitor.io', 'cronitor.link', 'monitor.io'] * 2)
