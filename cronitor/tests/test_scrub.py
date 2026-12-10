"""The filters that keep credentials out of events: by name, and inside text."""
import json
import os
import subprocess
import sys
import unittest

from cronitor import capture

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOSTILE_SIZE = 100 * 1000
# Seconds for one pattern on HOSTILE_SIZE characters. A linear pattern needs a few milliseconds.
TIME_BOUND = 1.0
# A pattern that is not linear does not come back on this size: the interpreter is stopped and the test fails.
GIVE_UP_AFTER = 60

TIMING_SCRIPT = r'''
import json, sys, time
from cronitor import capture

size = int(sys.argv[1])
inputs = {
    'sensitive words, no separator': 'token' * (size // 5),
    'name characters, then a sensitive word': 'a-' * (size // 2) + 'token',
    'name characters only': 'a' * size,
    'a sensitive word and a run of spaces': 'password' + ' ' * size + 'x',
    'pairs without a value': 'password=' * (size // 9),
    'pairs with an open quote': 'token="' * (size // 7),
    'short names': 'a=' * (size // 2),
    'separators only': ':= ' * (size // 3),
    'schemes without a token': 'bearer ' * (size // 7) + 'x',
    'a scheme and a run of spaces': 'basic' + ' ' * size,
}
timings = {}
for name, text in inputs.items():
    assert len(text) >= size - 10, name
    start = time.perf_counter()
    capture.scrub_text(text)
    timings[name] = time.perf_counter() - start
print(json.dumps(timings))
'''


def hostile_timings(script):
    """Run ``script`` in its own interpreter and return the seconds it printed for each input."""
    env = dict(os.environ, PYTHONPATH=ROOT)
    result = subprocess.run([sys.executable, '-c', script, str(HOSTILE_SIZE)], env=env, capture_output=True,
                            text=True, timeout=GIVE_UP_AFTER)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class ScrubTextTests(unittest.TestCase):

    def test_the_value_of_a_sensitive_pair_is_replaced_and_the_rest_is_kept(self):
        for text, expected in (
                ('token=abc123', 'token=[Filtered]'),
                ('GET /cb?user=ada&api_key=k-1&page=2', 'GET /cb?user=ada&api_key=[Filtered]&page=2'),
                ('{"username": "ada", "password": "hunter2"}', '{"username": "ada", "password": "[Filtered]"}'),
                ("{'X-Auth-Token': 'abc'}", "{'X-Auth-Token': '[Filtered]'}"),
                ('db.password = hunter2; retries = 3', 'db.password = [Filtered]; retries = 3'),
                ('PASSWORD:hunter2', 'PASSWORD:[Filtered]'),
                # a pair inside the value of a name that is not sensitive
                ('next=/cb?token=abc', 'next=/cb?token=[Filtered]'),
                ('token=password=abc', 'token=[Filtered]'),
                ('Authorization: Bearer abcdefgh12345678', 'Authorization: [Filtered]'),
                ('sent with Basic dXNlcjpwYXNzd29yZA== to the gateway', 'sent with [Filtered] to the gateway'),
        ):
            self.assertEqual(capture.scrub_text(text), expected)

    def test_text_without_a_sensitive_pair_is_not_changed(self):
        for text in ('', 'boom', 'retries=3 timeout=5', 'order 42: declined', 'the token expired',
                     'password', 'a token = ', 'tokens: {}', "KeyError: 'session'"):
            self.assertEqual(capture.scrub_text(text), text)

    def test_every_pattern_is_linear_on_100_kb_of_hostile_text(self):
        timings = hostile_timings(TIMING_SCRIPT)
        self.assertEqual({name: seconds for name, seconds in timings.items() if seconds > TIME_BOUND}, {})
        self.assertEqual(len(timings), 10)
