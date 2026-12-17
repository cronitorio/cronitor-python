import asyncio
import json
import unittest
from unittest.mock import patch

import monitorio
from monitorio import ingest, mcp
from monitorio.tests.envelope_parser import RecordingSend
from monitorio.tests.test_integrations import HAS_DJANGO, configure_django


def message(method='tools/call', request_id=1, **params):
    if method == 'tools/call':
        params = dict({'name': 'search', 'arguments': {'q': 'secret'}}, **params)
    return {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}


def answer(request_id=1, **fields):
    return json.dumps(dict({'jsonrpc': '2.0', 'id': request_id}, **(fields or {'result': {}}))).encode()


class McpTestCase(unittest.TestCase):

    def setUp(self):
        self.send = RecordingSend()
        self.addCleanup(ingest.set_transport, ingest.set_transport(ingest.Transport(send=self.send)))
        for name, value in (('ingest_key', 'ingest_key_1234'), ('environment', 'staging'), ('release', 'v1')):
            patcher = patch.object(monitorio, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(mcp._buffers, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, body, response=b'{}', status=200, http_method='POST', headers=None, **kwargs):
        mcp.record('acme', http_method, headers or {}, json.dumps(body).encode(), status, response, 0.25, **kwargs)

    def calls(self):
        monitorio.flush()
        payloads = [payload for _, payload in self.send.items('mcp_calls')]
        for payload in payloads:
            self.assertEqual((payload['server'], payload['environment'], payload['release']), ('acme', 'staging', 'v1'))
        return [call for payload in payloads for call in payload['calls']]

    def run_asgi(self, app, incoming, **kwargs):
        incoming, sent = list(incoming), []

        async def receive():
            return incoming.pop(0)

        async def send(event):
            sent.append(event)
        scope = {'type': 'http', 'path': '/mcp', 'method': 'POST', 'headers': [(b'User-Agent', b'codex/0.9 (mac)')]}
        asyncio.run(mcp.ASGIMiddleware(app, 'acme', **kwargs)(scope, receive, send))
        return sent


class RecordTests(McpTestCase):

    def test_outcomes(self):
        cases = [
            (200, answer(result={'content': []}), ('ok', 0)),
            (200, answer(result={'isError': True}), ('tool_error', 0)),
            (200, answer(error={'code': -32602, 'message': 'no'}), ('rpc_error', -32602)),
            (200, b'event: message\ndata: ' + answer(result={'isError': True}) + b'\n\n', ('tool_error', 0)),
            (200, answer(result={'content': [{'text': '{"error": "quoted"}'}]}), ('ok', 0)),
            (500, b'oops', ('http_error', 0)),
        ]
        for status, response, _ in cases:
            self.record(message(), response, status)
        self.assertEqual([(c['outcome'], c['error_code']) for c in self.calls()], [case[2] for case in cases])

    def test_a_call_carries_sizes_and_the_client_but_no_arguments(self):
        meta = {mcp.CLIENT_INFO: {'name': 'claude-code', 'version': '2.1'}, mcp.PROTOCOL_VERSION: '2026-07-28',
                'openai/session': 'conv-1'}
        self.record(message(_meta=meta), answer(), account=42)
        call, = self.calls()
        self.assertEqual({k: call[k] for k in ('tool', 'account', 'client', 'client_version', 'protocol', 'conversation',
                                               'duration_ms', 'response_bytes')},
                         {'tool': 'search', 'account': '42', 'client': 'claude-code', 'client_version': '2.1',
                          'protocol': '2026-07-28', 'conversation': 'conv-1', 'duration_ms': 250.0,
                          'response_bytes': len(answer())})
        self.assertNotIn('secret', json.dumps(call))

    def test_other_requests_are_counted(self):
        for _ in range(50):
            self.record(message('tools/list'), b'x' * 100)
            self.record(message(), b'', 401, headers={'user-agent': 'codex/0.9'})
            self.record({}, b'', 405, http_method='GET')
            self.record({}, b'', 200, http_method='GET')
            self.record({'method': 'notifications/initialized'}, b'', 202)
        counts = {(c['method'], c['status']): (c['count'], c['response_bytes']) for c in self.calls()}
        self.assertEqual(counts, {
            ('tools/list', 200): (50, 5000), ('tools/call', 401): (50, 0), ('GET', 405): (50, 0)})

    def test_a_started_task_has_no_duration(self):
        self.record(message(), answer(result={'task': {'taskId': 't'}}))
        self.assertEqual(self.calls()[0]['duration_ms'], 0)


class ASGITests(McpTestCase):

    def test_streamed_call(self):
        async def app(scope, receive, send):
            while (await receive()).get('more_body'):
                pass
            scope['account'] = 7
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'data: ', 'more_body': True})
            await send({'type': 'http.response.body', 'body': answer(result={'isError': True})})
        body = json.dumps(message()).encode()
        sent = self.run_asgi(app, [{'type': 'http.request', 'body': body[:20], 'more_body': True},
                                   {'type': 'http.request', 'body': body[20:]}], account=lambda scope: scope['account'])
        self.assertEqual(len(sent), 3)
        call, = self.calls()
        self.assertEqual((call['tool'], call['outcome'], call['account'], call['client'], call['client_version']),
                         ('search', 'tool_error', '7', 'codex', '0.9'))

    def test_client_that_goes_away(self):
        async def app(scope, receive, send):
            await receive()
            await receive()
        self.run_asgi(app, [{'type': 'http.request', 'body': json.dumps(message()).encode()},
                            {'type': 'http.disconnect'}])
        self.assertEqual(self.calls()[0]['outcome'], 'cancelled')


@unittest.skipUnless(HAS_DJANGO, 'Django is not installed')
class DjangoViewTests(McpTestCase):

    def test_view(self):
        configure_django()
        from django.http import HttpResponse
        from django.test import RequestFactory

        @mcp.django_view('acme', account=lambda request: request.account)
        def view(request):
            if request.headers.get('Authorization') is None:
                return HttpResponse(status=401)
            request.account = 42
            return HttpResponse(answer())
        factory, body = RequestFactory(), json.dumps(message())
        self.assertEqual(view(factory.post('/mcp', body, content_type='application/json')).status_code, 401)
        view(factory.post('/mcp', body, content_type='application/json', HTTP_AUTHORIZATION='Bearer x'))
        self.assertEqual([(c['outcome'], c['status'], c['account']) for c in self.calls()],
                         [('ok', 200, '42'), ('http_error', 401, None)])


if __name__ == '__main__':
    unittest.main()
