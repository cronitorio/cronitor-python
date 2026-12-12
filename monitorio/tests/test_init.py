"""monitorio.init() end to end: a fresh interpreter calls it, and everything it sends goes over
real HTTP to a server on this machine."""
import gzip
import os
import subprocess
import sys
import tempfile
import unittest

from monitorio.tests.envelope_parser import parse_envelope
from monitorio.tests.local_server import LocalServer

INGEST_KEY = '0123456789abcdef0123456789abcdef'
API_KEY = 'init-test-api-key-1234'

SCRIPT = r'''
import logging
import os
import threading
import urllib.request

import monitorio

returned = monitorio.init(
    ingest_key=os.environ['TEST_INGEST_KEY'], ingest_url=os.environ['TEST_INGEST_URL'], api_key=os.environ['TEST_API_KEY'],
    environment='test', release='1.2.3')
assert returned is None
monitorio.init(ingest_key=os.environ['TEST_INGEST_KEY'])     # a second call must not install anything twice

log = logging.getLogger('app.orders')
log.setLevel(logging.INFO)
log.addHandler(logging.NullHandler())
log.propagate = False

log.info('starting batch %s', 17)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
opener.open(os.environ['TEST_API_URL'] + '/v1/orders?token=abc', timeout=10).read()
monitorio.Monitor('nightly-import').ping(state='run')        # the SDK's own request: no breadcrumb


def charge(card_number='4242424242424242'):
    log.error('payment failed for %s', 'ord_3')


charge()


def work():
    raise RuntimeError('thread crash')


thread = threading.Thread(target=work)
thread.start()
thread.join()

raise ValueError('uncaught')
'''


class InitEndToEndTests(unittest.TestCase):

    def test_init_installs_capture_and_sends_events_over_http(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with LocalServer() as ingest_server, LocalServer() as api_server, tempfile.TemporaryDirectory() as directory:
            script = os.path.join(directory, 'app.py')
            with open(script, 'w') as handle:
                handle.write(SCRIPT)
            env = {name: value for name, value in os.environ.items() if not name.startswith(('CRONITOR_', 'MONITORIO_'))}
            env.update(PYTHONPATH=root, TEST_INGEST_KEY=INGEST_KEY, TEST_INGEST_URL=ingest_server.url,
                       TEST_API_KEY=API_KEY, TEST_API_URL=api_server.url)
            result = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True, timeout=120)

        # the uncaught exception still ends the process as it would without the SDK
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('ValueError: uncaught', result.stderr)
        self.assertIn('RuntimeError: thread crash', result.stderr)

        pings = [request for request in ingest_server.requests if request.method == 'GET']
        posts = [request for request in ingest_server.requests if request.method == 'POST']
        self.assertEqual([ping.path.split('?')[0] for ping in pings], ['/p/%s/nightly-import' % API_KEY])
        self.assertEqual([post.path for post in posts], ['/e'] * 3)
        for post in posts:
            self.assertTrue(post.headers['X-Sentry-Auth'].startswith('Sentry sentry_key=%s,' % INGEST_KEY))
            self.assertNotIn(API_KEY.encode(), gzip.decompress(post.body))
        events = {}
        for post in posts:
            header, items = parse_envelope(post.body)
            self.assertEqual([item_header['type'] for item_header, _ in items], ['event'])
            event = items[0][1]
            self.assertEqual(header['event_id'], event['event_id'])
            mechanism = event['exception']['values'][-1]['mechanism']['type'] if 'exception' in event else 'log'
            events[mechanism] = event
        self.assertEqual(sorted(events), ['excepthook', 'log', 'threading'])

        for event in events.values():
            self.assertEqual((event['environment'], event['release'], event['platform']), ('test', '1.2.3', 'python'))
            self.assertEqual(set(event['contexts']), {'runtime', 'os'})
            for value in event.get('exception', {}).get('values', []):
                for frame in value['stacktrace']['frames']:
                    self.assertNotIn('vars', frame)       # local variables are opt-in

        logged = events['log']
        self.assertEqual(logged['logger'], 'app.orders')
        self.assertEqual(logged['level'], 'error')
        self.assertEqual(logged['logentry'], {'message': 'payment failed for %s', 'params': ['ord_3'],
                                              'formatted': 'payment failed for ord_3'})
        crumbs = logged['breadcrumbs']['values']
        self.assertEqual([(crumb['type'], crumb.get('category'), crumb.get('message')) for crumb in crumbs],
                         [('log', 'app.orders', 'starting batch 17'), ('http', 'httplib', None)])
        self.assertEqual(crumbs[1]['data'], {'method': 'GET', 'url': api_server.url + '/v1/orders', 'status_code': 200})

        self.assertEqual(events['threading']['exception']['values'][-1]['mechanism'],
                         {'type': 'threading', 'handled': False})
        self.assertEqual(events['threading']['exception']['values'][-1]['value'], 'thread crash')
        uncaught = events['excepthook']['exception']['values'][-1]
        self.assertEqual((uncaught['type'], uncaught['value']), ('ValueError', 'uncaught'))
        self.assertEqual(uncaught['mechanism'], {'type': 'excepthook', 'handled': False})
        self.assertEqual(uncaught['stacktrace']['frames'][-1]['context_line'], "raise ValueError('uncaught')")
