import os
import subprocess
import sys
import textwrap
import threading
import unittest
from unittest.mock import patch

import cronitor

FAKE_API_KEY = 'cb54ac4fd16142469f2d84fc1bbebd84XXXDEADXXX'
ATTRIBUTES = [{'key': 'ping-decorator-test', 'name': 'Ping Decorator Test'}]

cronitor.api_key = FAKE_API_KEY
cronitor.timeout = 10


class SyncTests(unittest.TestCase):

    def test_00_monitor_attributes_are_put(self):
        with patch.object(cronitor, 'monitor_attributes', []), patch('cronitor.Monitor.put') as mock_put:
            @cronitor.job('ping-decorator-test', attributes={'name': 'Ping Decorator Test'})
            def function_call_with_attributes():
                return

            cronitor.sync_monitors(wait=0)
            mock_put.assert_called_once_with(ATTRIBUTES)
            self.assertEqual(cronitor.monitor_attributes, [])

            cronitor.sync_monitors(wait=0)
            mock_put.assert_called_once()

    def test_import_starts_a_thread_that_syncs_the_attributes_declared_by_then(self):
        self.assertIsInstance(cronitor.sync, threading.Thread)
        # A fresh interpreter, because the sync thread starts on import. Its one-second sleep is
        # held open until Monitor.put is mocked and the job is declared, so there is no race and
        # no request.
        script = textwrap.dedent('''
            import threading, time
            gate = threading.Event()
            time.sleep = lambda seconds: gate.wait(30)
            import cronitor
            from unittest.mock import patch
            with patch('cronitor.Monitor.put') as put:
                @cronitor.job('ping-decorator-test', attributes={'name': 'Ping Decorator Test'})
                def job():
                    return
                gate.set()
                cronitor.sync.join(30)
                put.assert_called_once_with(%r)
            print('synced')
        ''') % (ATTRIBUTES,)
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        env = dict(os.environ, PYTHONPATH=root, CRONITOR_API_KEY=FAKE_API_KEY)
        result = subprocess.run([sys.executable, '-c', script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, 'synced'), result.stderr)
