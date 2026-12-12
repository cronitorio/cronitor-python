"""Without monitorio.init(), capture_exception() and capture_message() send what 4.10.0 sent.

The shapes below were recorded by running SCRIPT against cronitor 4.10.0 installed from PyPI.
Everything this SDK has added to events since then (local variables, the runtime and os
contexts, breadcrumbs, request data) is opt-in through monitorio.init() or an explicit call.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = r'''
import gzip, json
import monitorio
from monitorio import ingest

calls = []


class Response(object):
    status_code = 200
    headers = {}


def send(url, data, headers, timeout):
    calls.append((data, headers))
    return Response()


ingest.set_transport(ingest.Transport(send=send))
monitorio.ingest_key = 'a' * 32
monitorio.environment = 'production'
monitorio.release = '1.2.3'


def fail(password='hunter2'):
    local_value = 42
    raise ValueError('boom')


try:
    fail()
except ValueError as e:
    monitorio.capture_exception(e, monitor='nightly', series='run-1', tags={'a': 'b'}, extra={'n': 1},
                               fingerprint=['x'])
monitorio.capture_message('hello', level='warning', tags={'a': 'b'}, extra={'n': 1})
monitorio.flush(2)


def shape(value):
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        shapes = {json.dumps(shape(item), sort_keys=True) for item in value}
        return [json.loads(text) for text in sorted(shapes)]
    return type(value).__name__


result = []
for data, headers in calls:
    header, item_header, payload = gzip.decompress(data).split(b'\n')[:3]
    result.append({'request_headers': sorted(headers), 'envelope': shape(json.loads(header)),
                   'item': shape(json.loads(item_header)), 'event': shape(json.loads(payload))})
print(json.dumps(result, sort_keys=True))
'''

SDK = {'name': 'str', 'version': 'str'}
ENVELOPE = {'dsn': 'str', 'event_id': 'str', 'sdk': SDK, 'sent_at': 'str'}
ITEM = {'content_type': 'str', 'length': 'int', 'type': 'str'}
REQUEST_HEADERS = ['Content-Encoding', 'Content-Type', 'User-Agent', 'X-Sentry-Auth']
FRAME = {'abs_path': 'str', 'context_line': 'str', 'filename': 'str', 'function': 'str', 'in_app': 'bool',
         'lineno': 'int', 'module': 'str', 'post_context': ['str'], 'pre_context': ['str']}
EXCEPTION_EVENT_4_10_0 = {
    'environment': 'str', 'event_id': 'str', 'extra': {'n': 'int'}, 'fingerprint': ['str'], 'level': 'str',
    'platform': 'str', 'release': 'str', 'sdk': SDK, 'server_name': 'str', 'timestamp': 'str',
    'tags': {'a': 'str', 'cronitor.monitor': 'str', 'cronitor.series': 'str'},
    'exception': {'values': [{
        'mechanism': {'handled': 'bool', 'type': 'str'}, 'module': 'NoneType', 'type': 'str', 'value': 'str',
        'stacktrace': {'frames': [FRAME]},
    }]},
}
MESSAGE_EVENT_4_10_0 = {
    'environment': 'str', 'event_id': 'str', 'extra': {'n': 'int'}, 'level': 'str', 'message': {'formatted': 'str'},
    'platform': 'str', 'release': 'str', 'sdk': SDK, 'server_name': 'str', 'tags': {'a': 'str'}, 'timestamp': 'str',
}
SENT_BY_4_10_0 = [
    {'request_headers': REQUEST_HEADERS, 'envelope': ENVELOPE, 'item': ITEM, 'event': EXCEPTION_EVENT_4_10_0},
    {'request_headers': REQUEST_HEADERS, 'envelope': ENVELOPE, 'item': ITEM, 'event': MESSAGE_EVENT_4_10_0},
]


class NoInitTests(unittest.TestCase):

    def test_events_have_the_shape_released_in_4_10_0(self):
        # a fresh interpreter, so the settings are the import-time defaults and nothing called init()
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env = {name: value for name, value in os.environ.items() if not name.startswith(('CRONITOR_', 'MONITORIO_'))}
        env['PYTHONPATH'] = root
        with tempfile.TemporaryDirectory() as directory:
            # a file, not -c, so the frames have source context
            script = os.path.join(directory, 'no_init_script.py')
            with open(script, 'w') as handle:
                handle.write(SCRIPT)
            result = subprocess.run([sys.executable, script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.maxDiff = None
        self.assertEqual(json.loads(result.stdout), SENT_BY_4_10_0)
