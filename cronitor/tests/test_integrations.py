import importlib.util
import logging
import sys
import threading
import unittest
from unittest.mock import patch

import cronitor
from cronitor import integrations
from cronitor.tests.test_capture import CaptureTestCase

HAS_DJANGO = importlib.util.find_spec('django') is not None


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
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False):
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


@unittest.skipUnless(HAS_DJANGO, 'django is not installed')
class DjangoTests(CaptureTestCase):

    @classmethod
    def setUpClass(cls):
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

    def test_view_exception_is_unhandled_with_request_and_no_pii_by_default(self):
        from django.core.handlers.base import BaseHandler
        from django.core.signals import got_request_exception
        from django.db.backends.utils import CursorWrapper
        from django.test import Client
        from cronitor import django as django_integration

        with patch.object(BaseHandler, 'get_response', BaseHandler.get_response), \
                patch.object(BaseHandler, 'get_response_async', BaseHandler.get_response_async), \
                patch.object(CursorWrapper, 'execute', CursorWrapper.execute), \
                patch.object(CursorWrapper, 'executemany', CursorWrapper.executemany):
            django_integration.install()
            try:
                Client(raise_request_exception=False).post(
                    '/orders/123/checkout?coupon=FALL', {'amount': '5', 'password': 'pw'},
                    HTTP_AUTHORIZATION='Bearer secret', HTTP_X_FORWARDED_FOR='203.0.113.9',
                    HTTP_COOKIE='sessionid=abc')
            finally:
                got_request_exception.disconnect(dispatch_uid='cronitor')
        event = self.only_event()
        self.assertEqual(event['exception']['values'][-1]['mechanism'], {'type': 'django', 'handled': False})
        self.assertEqual(event['transaction'], '/orders/{order_id}/checkout')
        request = event['request']
        self.assertEqual((request['method'], request['url'], request['query_string']),
                         ('POST', 'http://testserver/orders/123/checkout', 'coupon=FALL'))
        self.assertEqual(request['data'], {'amount': '5', 'password': '[Filtered]'})
        for header in ('Authorization', 'X-Forwarded-For', 'Cookie'):
            self.assertEqual(request['headers'][header], '[Filtered]')
        self.assertNotIn('cookies', request)
        self.assertNotIn('REMOTE_ADDR', request['env'])
        self.assertNotIn('user', event)
        self.assertEqual(event['breadcrumbs']['values'][-1]['category'], 'query')


def checkout(request, order_id):
    from django.db import connection
    request.POST.get('amount')
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
    raise ValueError('declined')


def __getattr__(name):
    if name == 'urlpatterns':
        from django.urls import path
        return [path('orders/<int:order_id>/checkout', checkout)]
    raise AttributeError(name)
