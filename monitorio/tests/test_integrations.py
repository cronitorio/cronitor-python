import contextlib
import importlib.util
import io
import json
import logging
import socket
import sys
import threading
import unittest
from unittest.mock import patch

import requests

import monitorio
from monitorio import ingest, integrations
from monitorio.tests.test_capture import ENVELOPE_DSN, CaptureTestCase

HAS_DJANGO = importlib.util.find_spec('django') is not None
HAS_FLASK = importlib.util.find_spec('flask') is not None
HAS_FASTAPI = importlib.util.find_spec('fastapi') is not None and importlib.util.find_spec('httpx') is not None


@contextlib.contextmanager
def flask_integration_installed():
    """Install the Flask integration for the block, then put Flask back as it was."""
    import flask
    from monitorio import flask as flask_integration
    with patch.object(flask.Flask, 'wsgi_app', flask.Flask.wsgi_app), \
            patch.object(flask.Flask, '__call__', flask.Flask.__call__):
        flask_integration.install()
        try:
            yield
        finally:
            flask.request_started.disconnect(flask_integration._on_request_started)
            flask.got_request_exception.disconnect(flask_integration._on_exception)


@contextlib.contextmanager
def django_integration_installed():
    """Install the Django integration for the block, then put Django back as it was."""
    from django.core.handlers.base import BaseHandler
    from django.core.signals import got_request_exception
    from django.db.backends.utils import CursorWrapper
    from monitorio import django as django_integration
    with patch.object(BaseHandler, 'get_response', BaseHandler.get_response), \
            patch.object(BaseHandler, 'get_response_async', BaseHandler.get_response_async), \
            patch.object(CursorWrapper, 'execute', CursorWrapper.execute), \
            patch.object(CursorWrapper, 'executemany', CursorWrapper.executemany):
        django_integration.install()
        try:
            yield
        finally:
            got_request_exception.disconnect(dispatch_uid='monitorio')


# what the new requests of the message tests send: a cookie, the peer address and X-Forwarded-For
CLIENT_SECRETS = ('cookie-secret', '203.0.113.9', '198.51.100.7')


def assert_request_message(case, event, transaction, url, tags, breadcrumbs):
    """``event`` is the warning 'stock is low' that a GET of ``url`` captured: a message and not
    an error, with the request, exactly these tags and breadcrumbs, and nothing of the client."""
    case.assertEqual((event['message'], event['level']), ({'formatted': 'stock is low'}, 'warning'))
    case.assertEqual(sorted(set(event) & {'exception', 'threads', 'stacktrace', 'user'}), [])
    case.assertNotIn('"mechanism"', json.dumps(event))
    case.assertEqual((event.get('transaction'), event['request']['method'], event['request']['url']),
                     (transaction, 'GET', url))
    case.assertEqual(event['tags'], tags)
    case.assertEqual([crumb['message'] for crumb in event.get('breadcrumbs', {}).get('values', [])], breadcrumbs)
    case.assertNotIn('cookies', event['request'])
    case.assertEqual([(path, value) for path, value in _leaves(event)
                      if any(secret in str(value) for secret in CLIENT_SECRETS)], [])


class UncaughtExceptionTests(CaptureTestCase):

    def test_excepthook_sends_unhandled_event_and_calls_previous_hook(self):
        calls = []
        with patch.object(sys, 'excepthook', lambda *args: calls.append(args)):
            integrations._install_excepthook()
            try:
                raise ValueError('crash')
            except ValueError as e:
                sys.excepthook(type(e), e, e.__traceback__)
        value = self.only_event()['exception']['values'][-1]
        self.assertEqual(value['mechanism'], {'type': 'excepthook', 'handled': False})
        self.assertEqual(len(calls), 1)

    def test_thread_exception_sends_unhandled_event(self):
        with patch.object(threading, 'excepthook', lambda args: None):
            integrations._install_threading()

            def work():
                raise RuntimeError('thread crash')
            thread = threading.Thread(target=work)
            thread.start()
            thread.join()
        value = self.only_event()['exception']['values'][-1]
        self.assertEqual(value['type'], 'RuntimeError')
        self.assertEqual(value['mechanism'], {'type': 'threading', 'handled': False})


class LoggingTests(CaptureTestCase):

    def test_error_records_are_events_and_info_records_are_breadcrumbs(self):
        log = logging.getLogger('app.orders')
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False), \
                monitorio.scope.isolated():        # or the breadcrumbs stay in the process-wide scope for later tests
            integrations._install_logging()
            log.info('starting batch %s', 17)
            log.error('payment failed for %s', 'ord_3')
            try:
                raise KeyError('missing')
            except KeyError:
                log.exception('charge blew up')
        message, exception = self.flushed_events()
        self.assertEqual(message['logger'], 'app.orders')
        self.assertEqual(message['logentry'], {'message': 'payment failed for %s', 'params': ['ord_3'],
                                               'formatted': 'payment failed for ord_3'})
        self.assertEqual(message['breadcrumbs']['values'][-1]['message'], 'starting batch 17')
        self.assertEqual(exception['exception']['values'][-1]['mechanism'], {'type': 'logging', 'handled': True})
        self.assertEqual(exception['level'], 'error')


    def test_access_log_lines_are_breadcrumbs_only_with_send_default_pii(self):
        line = '203.0.113.9:0 - "POST /orders/123 HTTP/1.1" 500'
        access_logs = [logging.getLogger(name) for name in ('uvicorn.access', 'gunicorn.access')]
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers))
            for log in access_logs:
                stack.enter_context(patch.object(log, 'level', logging.INFO))
                stack.enter_context(patch.object(log, 'propagate', False))
            integrations._install_logging()
            with monitorio.scope.isolated():
                for log in access_logs:
                    log.info(line)
                monitorio.capture_message('pii off')
            with monitorio.scope.isolated(), patch.object(monitorio, 'send_default_pii', True):
                for log in access_logs:
                    log.info(line)
                monitorio.capture_message('pii on')
        pii_off, pii_on = self.flushed_events()
        self.assertNotIn('breadcrumbs', pii_off)
        self.assertEqual([(crumb['category'], crumb['message']) for crumb in pii_on['breadcrumbs']['values']],
                         [('uvicorn.access', line), ('gunicorn.access', line)])


class HttpBreadcrumbTests(CaptureTestCase):

    def test_outbound_requests_are_breadcrumbs_without_the_query_string_and_the_sdks_own_are_not(self):
        import http.client
        import urllib.error
        import urllib.request
        from monitorio.tests.local_server import LocalServer

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with LocalServer() as api, LocalServer() as monitorio_host, \
                patch.object(http.client.HTTPConnection, 'putrequest', http.client.HTTPConnection.putrequest), \
                patch.object(http.client.HTTPConnection, 'getresponse', http.client.HTTPConnection.getresponse), \
                monitorio.scope.isolated():
            integrations._install_httplib()
            monitorio.ingest_url = monitorio_host.url
            opener.open(api.url + '/v1/orders?token=abc', timeout=10).read()
            requests.post(api.url + '/v1/charges', data=b'{}', timeout=10)
            api.status = 503
            with self.assertRaises(urllib.error.HTTPError):
                opener.open(api.url + '/v1/refunds', timeout=10)
            self.assertTrue(monitorio.Monitor('nightly-import').ping(state='run'))
            monitorio.capture_message('after the requests')
        self.assertEqual(len(monitorio_host.requests), 1)
        crumbs = self.only_event()['breadcrumbs']['values']
        self.assertEqual([(crumb['type'], crumb['category'], crumb['data']) for crumb in crumbs], [
            ('http', 'httplib', {'method': 'GET', 'url': api.url + '/v1/orders', 'status_code': 200}),
            ('http', 'httplib', {'method': 'POST', 'url': api.url + '/v1/charges', 'status_code': 200}),
            ('http', 'httplib', {'method': 'GET', 'url': api.url + '/v1/refunds', 'status_code': 503}),
        ])


class OwnTrafficTests(CaptureTestCase):
    """What the SDK itself sends must not come back as breadcrumbs: its URLs hold the API key."""

    API_KEY = 'SECRET-API-KEY-1234'

    def test_a_retried_ping_leaves_no_log_breadcrumb(self):
        from monitorio.monitor import retry_session
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        monitorio.api_key = self.API_KEY
        monitorio.ingest_url = 'http://127.0.0.1:%d' % port
        app_log = logging.getLogger('app.jobs')
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(monitorio.Monitor, '_req', retry_session(retries=1, backoff_factor=0)), \
                patch.object(app_log, 'level', logging.INFO), patch.object(app_log, 'propagate', False), \
                monitorio.scope.isolated():
            integrations._install_logging()
            app_log.info('job started')
            with self.assertLogs('urllib3.connectionpool', 'WARNING') as retries:
                with self.assertRaises(requests.exceptions.ConnectionError):
                    monitorio.Monitor('nightly-import').ping(state='run')
            monitorio.capture_message('after the ping')
        # urllib3 did log the ping URL, with the key in it, on this thread
        self.assertIn('/p/%s/nightly-import' % self.API_KEY, retries.output[0])
        event = self.only_event()
        self.assertEqual([(crumb['category'], crumb['message']) for crumb in event['breadcrumbs']['values']],
                         [('app.jobs', 'job started')])

    def test_the_api_key_a_monitor_was_given_is_removed_from_a_captured_ping_failure(self):
        from monitorio.monitor import retry_session
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        monitorio.ingest_url = 'http://127.0.0.1:%d' % port
        own_key, later_key = 'MONITOR-OWN-KEY-5678', 'MONITOR-LATER-KEY-9012'
        self.addCleanup(ingest._known_keys.clear)
        with patch.object(monitorio.Monitor, '_req', retry_session(retries=0, backoff_factor=0)):
            monitor = monitorio.Monitor('m2', api_key=own_key)
            for key in (own_key, later_key):
                monitor.api_key = key
                try:
                    monitor.ping(state='run')
                except requests.exceptions.ConnectionError as e:
                    # the text of the failed request holds the ping URL, and so the key
                    self.assertIn('/p/%s/m2' % key, str(e))
                    monitorio.capture_exception(e)
        events = self.flushed_events()
        self.assertEqual(len(events), 2)
        for event in events:
            text = json.dumps(event)
            self.assertNotIn(own_key, text)
            self.assertNotIn(later_key, text)
            self.assertIn('/p/[Filtered]/m2', event['exception']['values'][-1]['value'])

    def test_only_the_newest_hundred_monitor_keys_are_remembered(self):
        self.addCleanup(ingest._known_keys.clear)
        for number in range(250):
            monitorio.Monitor('m', api_key='tenant-key-%04d' % number)
        monitorio.Monitor('m', api_key='short')         # too short to be replaced without garbling events
        self.assertEqual(list(ingest._known_keys), ['tenant-key-%04d' % number for number in range(150, 250)])
        monitorio.capture_message('tenant-key-0249 tenant-key-0000 rest-api-key')
        self.assertEqual(self.only_event()['message']['formatted'], '[Filtered] tenant-key-0000 [Filtered]')

    def test_api_key_and_ingest_key_are_removed_from_all_event_text(self):
        monitorio.api_key = self.API_KEY
        ping_url = 'https://ingest.monitor.io/p/%s/nightly-import' % self.API_KEY
        with monitorio.scope.isolated():
            monitorio.add_breadcrumb(message='GET %s failed' % ping_url, category='app',
                                    data={'url': ping_url, 'sent_with': monitorio.ingest_key})
            monitorio.capture_message('could not ping %s (ingest key %s)' % (ping_url, monitorio.ingest_key),
                                     tags={'last_url': ping_url}, extra={'attempts': [ping_url]})
            try:
                raise ConnectionError('Max retries exceeded with url: /p/%s/nightly-import' % self.API_KEY)
            except ConnectionError as e:
                monitorio.capture_exception(e)
        self.assertTrue(monitorio.flush(2.0))
        for request in self.send.calls:
            header, items = request.envelope
            self.assertEqual(header['dsn'], ENVELOPE_DSN)          # the envelope still authenticates
            text = json.dumps(items)
            self.assertNotIn(self.API_KEY, text)
            self.assertNotIn(monitorio.ingest_key, text)
        message, exception = self.send.events()
        self.assertEqual(message['message']['formatted'],
                         'could not ping https://ingest.monitor.io/p/[Filtered]/nightly-import (ingest key [Filtered])')
        self.assertEqual(message['breadcrumbs']['values'][0]['data'],
                         {'url': 'https://ingest.monitor.io/p/[Filtered]/nightly-import', 'sent_with': '[Filtered]'})
        self.assertEqual(exception['exception']['values'][0]['value'],
                         'Max retries exceeded with url: /p/[Filtered]/nightly-import')


def configure_django():
    import django
    from django.conf import settings
    if not settings.configured:
        settings.configure(
            DEBUG=False, SECRET_KEY='test', ALLOWED_HOSTS=['testserver'], ROOT_URLCONF=__name__,
            INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes'],
            DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
            LOGGING_CONFIG=None,
        )
        django.setup()


@unittest.skipUnless(HAS_DJANGO, 'django is not installed')
class DjangoTests(CaptureTestCase):

    @classmethod
    def setUpClass(cls):
        configure_django()

    def test_view_exception_is_unhandled_with_request_and_no_pii_by_default(self):
        from django.test import Client

        with django_integration_installed():
            Client(raise_request_exception=False).post(
                '/orders/123/checkout?coupon=FALL&token=t-1', {'amount': '5', 'password': 'pw'},
                HTTP_AUTHORIZATION='Bearer secret', HTTP_X_FORWARDED_FOR='203.0.113.9',
                HTTP_COOKIE='sessionid=abc', HTTP_REFERER='https://ada:pw@ref.test/page?token=t-2&page=2')
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'django', 'handled': False})
        self.assertEqual(event['transaction'], '/orders/{order_id}/checkout')
        request = event['request']
        self.assertEqual((request['method'], request['url'], request['query_string']),
                         ('POST', 'http://testserver/orders/123/checkout', 'coupon=[Filtered]&token=[Filtered]'))
        self.assertNotIn('data', request)
        for header in ('Authorization', 'X-Forwarded-For', 'Cookie'):
            self.assertEqual(request['headers'][header], '[Filtered]')
        self.assertEqual(request['headers']['Referer'], 'https://ref.test/page?token=[Filtered]&page=[Filtered]')
        self.assertNotIn('cookies', request)
        self.assertNotIn('REMOTE_ADDR', request['env'])
        self.assertNotIn('user', event)
        self.assertEqual([(crumb['type'], crumb['category'], crumb['message'], crumb['data'])
                          for crumb in event['breadcrumbs']['values']],
                         [('query', 'query', 'SELECT ?', {'db.system': 'sqlite'}),
                          ('query', 'query', 'SELECT ?, ?, %s FROM (SELECT ? AS n) AS t WHERE n = ?', {'db.system': 'sqlite'})])
        self.assertEqual(_found(event, 'ada@example.test'), [])

    def test_form_fields_the_view_read_are_sent_only_with_send_default_pii(self):
        from django.test import Client

        with django_integration_installed():
            client = Client(raise_request_exception=False)
            fields = {'amount': '5', 'email': 'ada@example.test', 'password': 'pw'}
            client.post('/orders/123/checkout?coupon=FALL&token=t-1', fields)
            with patch.object(monitorio, 'send_default_pii', True):
                client.post('/orders/123/checkout?coupon=FALL&token=t-1', fields)
        default, with_pii = self.flushed_events()
        self.assertEqual((default['request']['query_string'], with_pii['request']['query_string']),
                         ('coupon=[Filtered]&token=[Filtered]', 'coupon=FALL&token=[Filtered]'))
        self.assertNotIn('data', default['request'])
        self.assertEqual(_found(default, 'ada@example.test'), [])
        self.assertEqual(with_pii['request']['data'],
                         {'amount': '5', 'email': 'ada@example.test', 'password': '[Filtered]'})

    def test_message_captured_in_a_view_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        from django.test import Client

        with django_integration_installed():
            for path in ('/orders/123/stock', '/stock'):
                response = Client().get(path, HTTP_COOKIE='sessionid=cookie-secret',
                                        HTTP_X_FORWARDED_FOR='198.51.100.7', REMOTE_ADDR='203.0.113.9')
                self.assertEqual(response.status_code, 200)
        first, second = self.flushed_events()
        assert_request_message(self, first, '/orders/{order_id}/stock', 'http://testserver/orders/123/stock',
                               {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, second, '/stock', 'http://testserver/stock', {}, [])


    def test_lazy_queryset_in_a_local_is_not_evaluated_by_the_capture(self):
        from django.contrib.auth.models import User
        from django.utils.functional import SimpleLazyObject
        monitorio.include_local_variables = True

        loaded = []

        def view():
            users = User.objects.filter(is_active=True)      # lazy: the app never runs this query
            user = SimpleLazyObject(lambda: loaded.append('user') or 'ada')     # like request.user
            pair = [user, users]
            try:
                raise ValueError('boom')
            except ValueError as e:
                monitorio.capture_exception(e)
            return users

        users = view()
        self.assertIsNone(users._result_cache)
        self.assertEqual(loaded, [])
        frame_vars = self.only_event()['exception']['values'][0]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars['users'], '<django.db.models.query.QuerySet>')
        self.assertEqual(frame_vars['user'], '<django.utils.functional.SimpleLazyObject>')
        self.assertEqual(frame_vars['pair'], '[<django.utils.functional.SimpleLazyObject>, '
                                             '<django.db.models.query.QuerySet>]')

    def call_asgi(self, path, headers=()):
        """One GET through Django's real ASGI handler, as uvicorn or daphne would make it."""
        import asyncio
        from django.core.handlers.asgi import ASGIHandler

        async def request():
            sent, body_read = [], []

            async def receive():
                if not body_read:
                    body_read.append(True)
                    return {'type': 'http.request', 'body': b'', 'more_body': False}
                await asyncio.sleep(3600)       # the client stays connected

            async def send(message):
                sent.append(message)

            asgi_scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
                          'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'query_string': b'', 'root_path': '',
                          'headers': [(b'host', b'testserver')] + list(headers), 'server': ('testserver', 80),
                          'client': ('203.0.113.9', 5000)}
            await ASGIHandler()(asgi_scope, receive, send)
            return sent
        return asyncio.run(request())

    def assert_unhandled_django_event(self, transaction, url):
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'django', 'handled': False})
        self.assertEqual((event.get('transaction'), event['request']['url']), (transaction, url))
        self.assertEqual(event['tags'], {'view': transaction})
        return event

    def test_async_view_exception_under_asgi_is_unhandled_with_request(self):
        with django_integration_installed():
            sent = self.call_asgi('/async/7')
        self.assertEqual(sent[0]['status'], 500)
        self.assert_unhandled_django_event('/async/{item_id}', 'http://testserver/async/7')
        monitorio.capture_message('after the request')
        self.assertEqual(self.flushed_events()[-1]['tags'], {})

    def test_message_captured_in_an_async_view_under_asgi_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        headers = [(b'cookie', b'sessionid=cookie-secret'), (b'x-forwarded-for', b'198.51.100.7')]
        with django_integration_installed():
            for path in ('/async/orders/123/stock', '/async/stock'):
                self.assertEqual(self.call_asgi(path, headers)[0]['status'], 200)
        first, second = self.flushed_events()
        assert_request_message(self, first, '/async/orders/{order_id}/stock',
                               'http://testserver/async/orders/123/stock', {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, second, '/async/stock', 'http://testserver/async/stock', {}, [])

    def test_error_in_a_sync_streaming_response_under_asgi_is_unhandled_with_request(self):
        import warnings
        with django_integration_installed(), warnings.catch_warnings():
            warnings.simplefilter('ignore')       # Django warns that a sync iterator is served asynchronously
            with self.assertRaises(ValueError):
                self.call_asgi('/stream')
        self.assert_unhandled_django_event('/stream', 'http://testserver/stream')

    def test_error_in_an_async_streaming_response_under_asgi_is_unhandled_with_request(self):
        with django_integration_installed():
            with self.assertRaises(ValueError):
                self.call_asgi('/astream')
        self.assert_unhandled_django_event('/astream', 'http://testserver/astream')

    def test_file_response_is_still_handed_to_the_servers_file_wrapper(self):
        from django.core.handlers.wsgi import WSGIHandler

        class FileWrapper(object):
            """What gunicorn, uWSGI and wsgiref put in environ['wsgi.file_wrapper'] to send a file with sendfile."""

            def __init__(self, filelike, block_size=8192):
                self.filelike = filelike

        environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/download', 'SERVER_NAME': 'testserver', 'SERVER_PORT': '80',
                   'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(), 'wsgi.file_wrapper': FileWrapper}
        with django_integration_installed():
            result = WSGIHandler()(environ, lambda status, headers: None)
        self.addCleanup(lambda: getattr(result, 'filelike', result).close())
        self.assertIsInstance(result, FileWrapper)


class WSGITests(CaptureTestCase):

    def test_error_while_streaming_the_body_is_unhandled_with_the_request_scope(self):
        from monitorio.wsgi import MonitorioWSGIMiddleware

        def app(environ, start_response):
            start_response('200 OK', [('Content-Type', 'text/plain')])
            monitorio.set_tag('order', '123')

            def body():
                yield b'first'
                monitorio.add_breadcrumb(message='streamed first chunk')
                raise ValueError('stream broke')
            return body()

        environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/export/123/550e8400-e29b-41d4-a716-446655440000',
                   'QUERY_STRING': 'q=1&otp=123456', 'SERVER_NAME': 'localhost',
                   'SERVER_PORT': '8000', 'HTTP_HOST': 'shop.test', 'HTTP_AUTHORIZATION': 'Bearer secret',
                   'HTTP_COOKIE': 'sessionid=abc',
                   'REMOTE_ADDR': '203.0.113.9', 'wsgi.url_scheme': 'https'}
        response = MonitorioWSGIMiddleware(app)(environ, lambda status, headers: None)
        with self.assertRaises(ValueError):
            list(response)
        monitorio.capture_message('after the request')

        event, after = self.flushed_events()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'wsgi', 'handled': False})
        self.assertEqual(event['tags'], {'order': '123'})
        self.assertEqual(event['breadcrumbs']['values'][-1]['message'], 'streamed first chunk')
        self.assertEqual(event['request']['url'], 'https://shop.test/export/123/550e8400-e29b-41d4-a716-446655440000')
        self.assertEqual(event['request']['query_string'], 'q=[Filtered]&otp=[Filtered]')
        self.assertEqual(event['transaction'], '/export/{id}/{id}')
        self.assertEqual(event['exception']['values'][-1]['stacktrace']['frames'][0]['function'], 'body')
        self.assertEqual(event['request']['headers']['Authorization'], '[Filtered]')
        self.assertNotIn('REMOTE_ADDR', event['request']['env'])
        with patch.object(monitorio, 'send_default_pii', True):
            with self.assertRaises(ValueError):
                list(MonitorioWSGIMiddleware(app)(environ, lambda status, headers: None))
            pii_event = self.flushed_events()[-1]
        self.assertEqual(pii_event['request']['query_string'], 'q=1&otp=[Filtered]')
        self.assertNotIn('cookies', pii_event['request'])
        self.assertEqual(pii_event['user'], {'ip_address': '203.0.113.9'})
        self.assertEqual(after['tags'], {})
        self.assertNotIn('request', after)

    def test_absolute_form_request_target_leaves_no_userinfo_in_the_event(self):
        # GET http://ada:hunter2@shop.test/orders/42?page=2 HTTP/1.1: werkzeug puts the authority of the
        # target into HTTP_HOST, wsgiref puts the whole target into PATH_INFO
        from monitorio.wsgi import MonitorioWSGIMiddleware

        def app(environ, start_response):
            raise ValueError('boom')

        base = {'REQUEST_METHOD': 'GET', 'QUERY_STRING': 'page=2', 'SERVER_NAME': 'localhost', 'SERVER_PORT': '8000',
                'wsgi.url_scheme': 'http'}
        for target in ({'HTTP_HOST': 'ada:hunter2@shop.test', 'PATH_INFO': '/orders/42'},
                       {'HTTP_HOST': 'shop.test', 'PATH_INFO': 'http://ada:hunter2@shop.test/orders/42'}):
            with self.assertRaises(ValueError):
                MonitorioWSGIMiddleware(app)(dict(base, **target), lambda status, headers: None)
        for event in self.flushed_events():
            self.assertEqual(_found(event, 'hunter2'), [])
            self.assertEqual((event['request']['url'], event['request']['headers']['Host'], event['transaction']),
                             ('http://shop.test/orders/42', 'shop.test', '/orders/{id}'))

    def test_message_captured_in_a_request_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        from monitorio.wsgi import MonitorioWSGIMiddleware

        def app(environ, start_response):
            if environ['PATH_INFO'] != '/health':
                monitorio.set_tag('order', '123')
                monitorio.add_breadcrumb(message='loaded order 123')
            monitorio.capture_message('stock is low', level='warning')
            start_response('200 OK', [('Content-Type', 'text/plain')])
            return [b'ok']

        def get(path):
            environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': path, 'SERVER_NAME': 'localhost', 'SERVER_PORT': '8000',
                       'HTTP_HOST': 'shop.test', 'HTTP_COOKIE': 'sessionid=cookie-secret',
                       'HTTP_X_FORWARDED_FOR': '198.51.100.7', 'REMOTE_ADDR': '203.0.113.9', 'wsgi.url_scheme': 'https'}
            statuses = []
            body = MonitorioWSGIMiddleware(app)(environ, lambda status, headers: statuses.append(status))
            self.assertEqual((statuses, list(body)), (['200 OK'], [b'ok']))

        get('/orders/123/stock')
        get('/health')
        first, second = self.flushed_events()
        assert_request_message(self, first, '/orders/{id}/stock', 'https://shop.test/orders/123/stock',
                               {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, second, '/health', 'https://shop.test/health', {}, [])


class RequestSecretsInLocalsTests(CaptureTestCase):
    """With local variables on, what the request block filters must not leave inside frame variables."""

    SECRETS = ('secret-token', 'abc123', 'key-1', '203.0.113.9', 'hunter2')

    def setUp(self):
        super().setUp()
        monitorio.include_local_variables = True

    def assert_no_secrets(self, event):
        frames = [frame for value in event['exception']['values'] for frame in value['stacktrace']['frames']]
        self.assertTrue(any(frame.get('vars') for frame in frames))
        # the source lines of these tests hold the secrets as literals, so source context is not searched
        leaks = [(path, value) for path, value in _leaves(event) for secret in self.SECRETS
                 if secret in str(value) and 'context' not in path]
        self.assertEqual(leaks, [])

    def test_wsgi_environ_is_not_serialized(self):
        from monitorio.wsgi import MonitorioWSGIMiddleware

        def app(environ, start_response):
            request_body = environ['wsgi.input'].read()
            raise ValueError('wsgi boom')

        environ = {'REQUEST_METHOD': 'POST', 'PATH_INFO': '/login', 'SERVER_NAME': 'localhost', 'SERVER_PORT': '80',
                   'wsgi.version': (1, 0), 'wsgi.url_scheme': 'http',
                   'wsgi.input': io.BytesIO(b'{"username": "ada", "password": "hunter2"}'),
                   'HTTP_AUTHORIZATION': 'Bearer secret-token', 'HTTP_COOKIE': 'sessionid=abc123',
                   'HTTP_X_API_KEY': 'key-1', 'REMOTE_ADDR': '203.0.113.9'}
        with self.assertRaises(ValueError):
            MonitorioWSGIMiddleware(app)(environ, lambda status, headers: None)
        event = self.only_event()
        self.assert_no_secrets(event)
        self.assertEqual(event['exception']['values'][-1]['stacktrace']['frames'][-1]['vars']['environ'], '<WSGI environ>')

    def test_asgi_scope_and_body_are_not_serialized(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            message = await receive()
            payload = json.loads(message['body'])
            raise ValueError('asgi boom')

        async def receive():
            return {'type': 'http.request', 'body': b'{"username": "ada", "password": "hunter2"}'}

        async def send(message):
            pass

        asgi_scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'method': 'POST', 'scheme': 'http', 'path': '/login',
                      'query_string': b'', 'server': ('shop.test', 80), 'client': ('203.0.113.9', 5000),
                      'headers': [(b'host', b'shop.test'), (b'content-type', b'application/json'),
                                  (b'authorization', b'Bearer secret-token'), (b'cookie', b'sessionid=abc123'),
                                  (b'x-api-key', b'key-1')]}
        with self.assertRaises(ValueError):
            asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, receive, send))
        event = self.only_event()
        self.assert_no_secrets(event)
        frame_vars = event['exception']['values'][-1]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars['asgi_scope'], '<ASGI scope>')
        self.assertEqual(frame_vars['payload'], "{'username': 'ada', 'password': [Filtered]}")

    @unittest.skipUnless(HAS_FLASK, 'flask is not installed')
    def test_flask_request_objects_are_not_serialized(self):
        import flask
        from monitorio import flask as flask_integration

        app = flask.Flask('shop')

        @app.post('/login')
        def login():
            request = flask.request._get_current_object()
            body = flask.request.get_json()
            raise ValueError('flask boom')

        with flask_integration_installed():
            app.test_client().post(
                '/login?token=abc123', json={'username': 'ada', 'password': 'hunter2'},
                headers={'Authorization': 'Bearer secret-token', 'Cookie': 'sessionid=abc123', 'X-Api-Key': 'key-1'},
                environ_base={'REMOTE_ADDR': '203.0.113.9'})
        event = self.only_event()
        self.assertEqual(event['request']['query_string'], 'token=[Filtered]')
        self.assert_no_secrets(event)
        frame_vars = event['exception']['values'][-1]['stacktrace']['frames'][-1]['vars']
        self.assertTrue(frame_vars['request'].startswith('<'), frame_vars['request'])
        self.assertEqual(frame_vars['body'], "{'password': [Filtered], 'username': 'ada'}")


    @unittest.skipUnless(HAS_FASTAPI, 'fastapi or httpx is not installed')
    def test_fastapi_scope_request_and_body_are_not_serialized(self):
        import fastapi
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from monitorio import starlette as starlette_integration

        app = fastapi.FastAPI()

        @app.post('/login')
        async def login(request: fastapi.Request, payload: dict):
            raise ValueError('fastapi boom')

        async def from_client(asgi_scope, receive, send):
            # sets the client address the way a server does; TestClient(client=...) needs Starlette 0.35
            await app(dict(asgi_scope, client=('203.0.113.9', 5000)), receive, send)

        with patch.object(Starlette, '__call__', Starlette.__call__):
            starlette_integration.install()
            TestClient(from_client, raise_server_exceptions=False).post(
                '/login', json={'username': 'ada', 'password': 'hunter2'},
                headers={'Authorization': 'Bearer secret-token', 'Cookie': 'sessionid=abc123', 'X-Api-Key': 'key-1'})
        event = self.only_event()
        self.assert_no_secrets(event)
        frame_vars = event['exception']['values'][-1]['stacktrace']['frames'][-1]['vars']
        self.assertEqual(frame_vars['payload'], "{'username': 'ada', 'password': [Filtered]}")
        self.assertEqual(frame_vars['request'], '<starlette.requests.Request>')


class ASGITests(CaptureTestCase):

    def test_raw_asgi_error_has_normalized_path_transaction_and_no_cookies_or_user_ip(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            raise ValueError('asgi boom')

        async def receive():
            return {'type': 'http.request', 'body': b''}

        async def send(message):
            pass

        asgi_scope = {'type': 'http', 'method': 'GET', 'scheme': 'http', 'path': '/users/42/orders/abc123def456abc123',
                      'query_string': b'page=2&code=c-1', 'server': ('shop.test', 80), 'client': ('203.0.113.9', 5000),
                      'headers': [(b'host', b'shop.test'), (b'cookie', b'sessionid=abc'),
                                  (b'x-forwarded-for', b'198.51.100.7')]}
        with patch.object(monitorio, 'send_default_pii', True):
            with self.assertRaises(ValueError):
                asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, receive, send))
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'asgi', 'handled': False})
        self.assertEqual(event['transaction'], '/users/{id}/orders/{id}')
        self.assertEqual(event['request']['query_string'], 'page=2&code=[Filtered]')
        self.assertNotIn('cookies', event['request'])
        self.assertEqual(event['request']['env'], {'REMOTE_ADDR': '203.0.113.9'})
        self.assertNotIn('user', event)

    def test_message_captured_in_a_request_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            if asgi_scope['path'] != '/health':
                monitorio.set_tag('order', '123')
                monitorio.add_breadcrumb(message='loaded order 123')
            monitorio.capture_message('stock is low', level='warning')
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'ok'})

        async def receive():
            return {'type': 'http.request', 'body': b''}

        async def get(path):
            sent = []

            async def send(message):
                sent.append(message)

            asgi_scope = {'type': 'http', 'method': 'GET', 'scheme': 'http', 'path': path, 'query_string': b'',
                          'server': ('shop.test', 80), 'client': ('203.0.113.9', 5000),
                          'headers': [(b'host', b'shop.test'), (b'cookie', b'sessionid=cookie-secret'),
                                      (b'x-forwarded-for', b'198.51.100.7')]}
            await MonitorioASGIMiddleware(app)(asgi_scope, receive, send)
            self.assertEqual([message.get('status', message.get('body')) for message in sent], [200, b'ok'])

        async def two_requests():       # one after the other in the same task, so in the same context
            await get('/orders/123/stock')
            await get('/health')

        asyncio.run(two_requests())
        first, second = self.flushed_events()
        assert_request_message(self, first, '/orders/{id}/stock', 'http://shop.test/orders/123/stock',
                               {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, second, '/health', 'http://shop.test/health', {}, [])


    def test_absolute_form_request_target_leaves_no_userinfo_or_fragment_in_the_event(self):
        # GET http://ada:hunter2@shop.test/orders/42?page=2#frag HTTP/1.1, as uvicorn hands it on
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            raise ValueError('asgi boom')

        asgi_scope = {'type': 'http', 'method': 'GET', 'scheme': 'http', 'server': ('shop.test', 80),
                      'path': 'http://ada:hunter2@shop.test/orders/42', 'query_string': b'page=2#secret-fragment',
                      'headers': [(b'host', b'shop.test')]}
        with self.assertRaises(ValueError):
            asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, None, None))
        event = self.only_event()
        self.assertEqual(_found(event, 'hunter2') + _found(event, 'secret-fragment'), [])
        self.assertEqual((event['request']['url'], event['request']['query_string'], event['transaction']),
                         ('http://shop.test/orders/42', 'page=[Filtered]', '/orders/{id}'))

    def test_json_body_that_is_a_list_is_scrubbed(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            await receive()
            raise ValueError('asgi boom')

        async def receive():
            return {'type': 'http.request', 'body': b'[{"username": "ada", "password": "hunter2"}, "4242424242424242"]'}

        async def send(message):
            pass

        asgi_scope = {'type': 'http', 'method': 'POST', 'scheme': 'http', 'path': '/users', 'query_string': b'',
                      'server': ('shop.test', 80), 'headers': [(b'content-type', b'application/json')]}
        with patch.object(monitorio, 'send_default_pii', True):
            with self.assertRaises(ValueError):
                asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, receive, send))
        self.assertEqual(self.only_event()['request']['data'],
                         [{'username': 'ada', 'password': '[Filtered]'}, '[Filtered]'])

    def test_body_is_neither_recorded_nor_sent_without_send_default_pii(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        handed_to_the_app = []

        async def app(asgi_scope, receive, send):
            handed_to_the_app.append(receive)
            await receive()
            raise ValueError('asgi boom')

        async def receive():
            return {'type': 'http.request', 'body': b'{"email": "ada@example.test", "password": "hunter2"}'}

        async def send(message):
            pass

        def post():
            asgi_scope = {'type': 'http', 'method': 'POST', 'scheme': 'http', 'path': '/users', 'query_string': b'',
                          'server': ('shop.test', 80), 'headers': [(b'content-type', b'application/json')]}
            with self.assertRaises(ValueError):
                asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, receive, send))

        post()
        with patch.object(monitorio, 'send_default_pii', True):
            post()
        default, with_pii = self.flushed_events()
        self.assertNotIn('data', default['request'])
        self.assertEqual(_found(default, 'ada@example.test'), [])
        # without the option the app reads from the server directly: no copy of the body is kept
        self.assertIs(handed_to_the_app[0], receive)
        self.assertIsNot(handed_to_the_app[1], receive)
        self.assertEqual(with_pii['request']['data'], {'email': 'ada@example.test', 'password': '[Filtered]'})

    def test_body_recorded_with_send_default_pii_is_not_sent_once_the_option_is_off(self):
        import asyncio
        from monitorio.asgi import MonitorioASGIMiddleware

        async def app(asgi_scope, receive, send):
            await receive()
            monitorio.send_default_pii = False
            raise ValueError('asgi boom')

        async def receive():
            return {'type': 'http.request', 'body': b'{"email": "ada@example.test"}'}

        async def send(message):
            pass

        asgi_scope = {'type': 'http', 'method': 'POST', 'scheme': 'http', 'path': '/users', 'query_string': b'',
                      'server': ('shop.test', 80), 'headers': [(b'content-type', b'application/json')]}
        monitorio.send_default_pii = True
        with self.assertRaises(ValueError):
            asyncio.run(MonitorioASGIMiddleware(app)(asgi_scope, receive, send))
        self.assertNotIn('data', self.only_event()['request'])


@unittest.skipUnless(HAS_FLASK, 'flask is not installed')
class FlaskTests(CaptureTestCase):

    def test_view_exception_is_one_unhandled_event_with_endpoint_and_parsed_form(self):
        import flask
        from monitorio import flask as flask_integration

        app = flask.Flask('shop')

        @app.post('/orders/<int:order_id>/checkout')
        def checkout(order_id):
            flask.request.form.get('amount')
            raise ValueError('declined')

        with flask_integration_installed():
            app.test_client().post('/orders/123/checkout', data={'amount': '5', 'password': 'pw'},
                                   headers={'Authorization': 'Bearer secret', 'X-Forwarded-For': '203.0.113.9'})
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'flask', 'handled': False})
        self.assertEqual(event['transaction'], 'checkout')
        self.assertEqual(event['request']['method'], 'POST')
        self.assertNotIn('data', event['request'])
        for header in ('Authorization', 'X-Forwarded-For'):
            self.assertEqual(event['request']['headers'][header], '[Filtered]')
        self.assertNotIn('user', event)

    def test_parsed_form_and_json_are_sent_only_with_send_default_pii(self):
        import flask

        app = flask.Flask('shop')

        @app.post('/form')
        def form():
            flask.request.form.get('amount')
            raise ValueError('declined')

        @app.post('/json')
        def as_json():
            flask.request.get_json()
            raise ValueError('declined')

        def post_both():
            client = app.test_client()
            client.post('/form', data={'amount': '5', 'email': 'ada@example.test', 'password': 'pw'})
            client.post('/json', json={'amount': 5, 'payer': {'email': 'ada@example.test', 'token': 't-1'}})

        with flask_integration_installed():
            post_both()
            with patch.object(monitorio, 'send_default_pii', True):
                post_both()
        events = self.flushed_events()
        for default in events[:2]:
            self.assertNotIn('data', default['request'])
            self.assertEqual(_found(default, 'ada@example.test'), [])
        self.assertEqual(events[2]['request']['data'],
                         {'amount': '5', 'email': 'ada@example.test', 'password': '[Filtered]'})
        self.assertEqual(events[3]['request']['data'],
                         {'amount': 5, 'payer': {'email': 'ada@example.test', 'token': '[Filtered]'}})


    def test_absolute_form_request_target_leaves_no_userinfo_in_the_event(self):
        import flask

        app = flask.Flask('shop')

        @app.get('/orders/<int:order_id>')
        def show_order(order_id):
            raise ValueError('boom')

        with flask_integration_installed():
            # what werkzeug's server makes of GET http://ada:hunter2@shop.test/orders/42 HTTP/1.1
            app.test_client().get('/orders/42', headers={'Host': 'ada:hunter2@shop.test'})
        event = self.only_event()
        self.assertEqual(_found(event, 'hunter2'), [])
        self.assertEqual((event['request']['url'], event['request']['headers']['Host']),
                         ('http://shop.test/orders/42', 'shop.test'))

    def test_app_whose_wsgi_app_was_wrapped_before_install_still_gets_a_scope_per_request(self):
        import flask
        from werkzeug.middleware.proxy_fix import ProxyFix

        def forget():
            monitorio.scope._global_scope.tags.clear()
            monitorio.scope._global_scope.user = None
        self.addCleanup(forget)

        app = flask.Flask('shop')

        @app.get('/orders/<int:order_id>')
        def show_order(order_id):
            monitorio.set_tag('order', str(order_id))
            monitorio.set_user({'id': 'user-%d' % order_id})
            raise ValueError('boom')

        @app.get('/other')
        def other():
            raise KeyError('other')

        app.wsgi_app = ProxyFix(app.wsgi_app)     # the documented way to add middleware, done before init()
        with flask_integration_installed():
            client = app.test_client()
            client.get('/orders/42')
            client.get('/other')
        first, second = self.flushed_events()
        self.assertEqual((first['transaction'], first['request']['url']), ('show_order', 'http://localhost/orders/42'))
        self.assertEqual((first['tags'], first['user']), ({'order': '42'}, {'id': 'user-42'}))
        self.assertEqual((second['transaction'], second['request']['url']), ('other', 'http://localhost/other'))
        self.assertEqual(second['tags'], {})
        self.assertNotIn('user', second)

    def test_message_captured_in_a_view_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        import flask

        app = flask.Flask('shop')

        @app.get('/orders/<int:order_id>/stock')
        @app.get('/stock')
        def stock(order_id=None):
            low_stock(order_id)
            return 'ok'

        with flask_integration_installed():
            client = app.test_client(use_cookies=False)     # or the client replaces the Cookie header with its own jar
            for path in ('/orders/123/stock', '/stock'):
                response = client.get(path, environ_base={'REMOTE_ADDR': '203.0.113.9'}, headers={
                    'Cookie': 'sessionid=cookie-secret', 'X-Forwarded-For': '198.51.100.7'})
                self.assertEqual(response.status_code, 200)
        first, second = self.flushed_events()
        assert_request_message(self, first, 'stock', 'http://localhost/orders/123/stock',
                               {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, second, 'stock', 'http://localhost/stock', {}, [])

    def test_without_signals_nothing_is_patched_and_a_warning_says_so(self):
        # Flask older than 2.3 raises this from every signal method when blinker is not installed
        import flask
        no_blinker = RuntimeError('Signalling support is unavailable because the blinker library is not installed.')
        call, wsgi_app = flask.Flask.__call__, flask.Flask.wsgi_app
        with patch.object(flask.Flask, '__call__', call), patch.object(flask.Flask, 'wsgi_app', wsgi_app), \
                patch.object(integrations, '_installed', set()), \
                patch.object(flask.request_started, 'connect', side_effect=no_blinker), \
                patch.object(flask.request_started, 'disconnect', side_effect=no_blinker):
            with self.assertLogs('monitorio', 'WARNING') as logs:
                integrations._install_framework('flask', 'flask')
            self.assertNotIn('flask', integrations._installed)
            self.assertIs(flask.Flask.__call__, call)
            self.assertIs(flask.Flask.wsgi_app, wsgi_app)
        self.assertIn('the flask integration was not installed', logs.output[0])
        self.assertIn('blinker', logs.output[0])

    def test_json_body_that_is_a_list_is_scrubbed(self):
        import flask
        from monitorio import flask as flask_integration

        app = flask.Flask('shop')

        @app.post('/users')
        def create_users():
            flask.request.get_json()
            raise ValueError('rejected')

        with flask_integration_installed(), patch.object(monitorio, 'send_default_pii', True):
            app.test_client().post('/users', json=[{'username': 'ada', 'password': 'hunter2'}, '4242424242424242'])
        self.assertEqual(self.only_event()['request']['data'],
                         [{'password': '[Filtered]', 'username': 'ada'}, '[Filtered]'])


@unittest.skipUnless(HAS_FLASK, 'flask is not installed')
class NestedMiddlewareTests(CaptureTestCase):

    def test_raw_wsgi_middleware_around_flask_keeps_the_flask_transaction_and_cookies(self):
        import flask
        from monitorio import flask as flask_integration
        from monitorio.wsgi import MonitorioWSGIMiddleware

        app = flask.Flask('shop')

        @app.get('/orders/<int:order_id>')
        def show_order(order_id):
            raise ValueError('boom')

        with flask_integration_installed(), patch.object(monitorio, 'send_default_pii', True):
            try:
                MonitorioWSGIMiddleware(app.wsgi_app)(
                    {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/orders/42', 'SERVER_NAME': 'localhost',
                     'SERVER_PORT': '80', 'HTTP_COOKIE': 'session=abc', 'wsgi.url_scheme': 'http'},
                    lambda status, headers: None)
            except ValueError:
                pass
        event = self.only_event()
        self.assertEqual(event['transaction'], 'show_order')
        self.assertEqual(event['request']['cookies'], {'session': '[Filtered]'})


@unittest.skipUnless(HAS_FASTAPI, 'fastapi or httpx is not installed')
class FastAPITests(CaptureTestCase):

    def test_route_exception_is_unhandled_with_route_path_as_transaction(self):
        import fastapi
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from monitorio import starlette as starlette_integration

        app = fastapi.FastAPI()

        @app.post('/orders/{order_id}')
        async def order(order_id: int, request: fastapi.Request):
            await request.json()
            monitorio.set_tag('order', str(order_id))
            raise ValueError('declined')

        with patch.object(Starlette, '__call__', Starlette.__call__):
            starlette_integration.install()
            TestClient(app, raise_server_exceptions=False).post(
                '/orders/123?coupon=FALL&pin=4321', json={'amount': 5, 'payer': {'api_key': 'k', 'numbers': ['4242424242424242']}},
                headers={'Cookie': 'sessionid=abc', 'X-Forwarded-For': '203.0.113.9'})
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'starlette', 'handled': False})
        self.assertEqual(event['transaction'], '/orders/{order_id}')
        self.assertEqual(event['tags'], {'order': '123'})
        self.assertEqual((event['request']['url'], event['request']['query_string']),
                         ('http://testserver/orders/123', 'coupon=[Filtered]&pin=[Filtered]'))
        self.assertNotIn('data', event['request'])
        for header in ('cookie', 'x-forwarded-for'):
            self.assertEqual(event['request']['headers'][header], '[Filtered]')
        self.assertNotIn('user', event)
        self.assertEqual(event['exception']['values'][-1]['stacktrace']['frames'][0]['module'], 'starlette.applications')

    def test_json_body_the_route_read_is_sent_only_with_send_default_pii(self):
        import fastapi
        from fastapi.testclient import TestClient
        from starlette.applications import Starlette
        from monitorio import starlette as starlette_integration

        app = fastapi.FastAPI()

        @app.post('/orders/{order_id}')
        async def order(order_id: int, request: fastapi.Request):
            await request.json()
            raise ValueError('declined')

        body = {'amount': 5, 'payer': {'email': 'ada@example.test', 'api_key': 'k', 'numbers': ['4242424242424242']}}
        with patch.object(Starlette, '__call__', Starlette.__call__):
            starlette_integration.install()
            client = TestClient(app, raise_server_exceptions=False)
            client.post('/orders/123?coupon=FALL&pin=4321', json=body)
            with patch.object(monitorio, 'send_default_pii', True):
                client.post('/orders/123?coupon=FALL&pin=4321', json=body)
        default, with_pii = self.flushed_events()
        self.assertNotIn('data', default['request'])
        self.assertEqual(_found(default, 'ada@example.test'), [])
        self.assertEqual(with_pii['request']['data'], {'amount': 5, 'payer': {
            'email': 'ada@example.test', 'api_key': '[Filtered]', 'numbers': ['[Filtered]']}})
        self.assertEqual((default['request']['query_string'], with_pii['request']['query_string']),
                         ('coupon=[Filtered]&pin=[Filtered]', 'coupon=FALL&pin=[Filtered]'))

    def test_message_captured_in_an_endpoint_has_the_request_and_only_its_own_tag_and_breadcrumb(self):
        import asyncio
        import fastapi
        import httpx
        from starlette.applications import Starlette
        from monitorio import starlette as starlette_integration

        app = fastapi.FastAPI()

        @app.get('/orders/{order_id}/stock')
        async def stock(order_id: int):
            low_stock(order_id)

        @app.get('/threadpool/orders/{order_id}/stock')
        def stock_in_a_worker_thread(order_id: int):      # FastAPI runs a function that is not async in its threadpool
            low_stock(order_id)

        @app.get('/stock')
        async def all_stock():
            low_stock()

        async def three_requests():
            # In one task of a loop on the main thread, as under uvicorn. TestClient runs each request in a
            # thread of its own, and a thread has its own scope even when the integration isolates nothing.
            transport = httpx.ASGITransport(app=app, client=('203.0.113.9', 5000))
            async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
                for path in ('/orders/123/stock', '/threadpool/orders/456/stock', '/stock'):
                    response = await client.get(path, headers={'Cookie': 'sessionid=cookie-secret',
                                                               'X-Forwarded-For': '198.51.100.7'})
                    self.assertEqual(response.status_code, 200)

        with patch.object(Starlette, '__call__', Starlette.__call__):
            starlette_integration.install()
            asyncio.run(three_requests())
        first, in_thread, last = self.flushed_events()
        assert_request_message(self, first, '/orders/{order_id}/stock', 'http://testserver/orders/123/stock',
                               {'order': '123'}, ['loaded order 123'])
        assert_request_message(self, in_thread, '/threadpool/orders/{order_id}/stock',
                               'http://testserver/threadpool/orders/456/stock', {'order': '456'}, ['loaded order 456'])
        assert_request_message(self, last, '/stock', 'http://testserver/stock', {}, [])


def _leaves(value, path=''):
    """Every (path, scalar) in a JSON-like value."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, '%s.%s' % (path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _leaves(item, '%s[%d]' % (path, index))
    else:
        yield path, value


def _found(event, needle):
    """Where ``needle`` is in ``event``. Source context is left out: it shows the literals of the test itself."""
    return [path for path, value in _leaves(event) if needle in str(value) and 'context' not in path]


def checkout(request, order_id):
    from django.db import connection
    request.POST.get('amount')
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.execute("SELECT 'ada@example.test', 42, %s FROM (SELECT 7 AS n) AS t WHERE n = 7", ['bound'])
    raise ValueError('declined')


def low_stock(order_id=None):
    """What the views of the message tests do: a tag and a breadcrumb when there is an order, then a warning."""
    if order_id is not None:
        monitorio.set_tag('order', str(order_id))
        monitorio.add_breadcrumb(message='loaded order %d' % order_id)
    monitorio.capture_message('stock is low', level='warning')


def stock(request, order_id=None):
    from django.http import HttpResponse
    low_stock(order_id)
    return HttpResponse('ok')


async def async_stock(request, order_id=None):
    from django.http import HttpResponse
    low_stock(order_id)
    return HttpResponse('ok')


def download(request):
    from django.http import FileResponse
    return FileResponse(open(__file__, 'rb'))


async def async_item(request, item_id):
    monitorio.set_tag('view', '/async/{item_id}')
    raise ValueError('async boom')


def stream(request):
    from django.http import StreamingHttpResponse
    monitorio.set_tag('view', '/stream')

    def body():
        yield b'first'
        raise ValueError('stream broke')
    return StreamingHttpResponse(body())


async def astream(request):
    from django.http import StreamingHttpResponse
    monitorio.set_tag('view', '/astream')

    async def body():
        yield b'first'
        raise ValueError('stream broke')
    return StreamingHttpResponse(body())


def __getattr__(name):
    if name == 'urlpatterns':
        from django.urls import path
        return [path('orders/<int:order_id>/checkout', checkout), path('download', download),
                path('async/<int:item_id>', async_item), path('stream', stream), path('astream', astream),
                path('orders/<int:order_id>/stock', stock), path('stock', stock),
                path('async/orders/<int:order_id>/stock', async_stock), path('async/stock', async_stock)]
    raise AttributeError(name)
