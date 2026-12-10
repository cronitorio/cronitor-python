"""The filters that keep credentials out of events: by name, and inside text."""
import json
import logging
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import cronitor
from cronitor import capture, integrations, web
from cronitor.tests.test_capture import CaptureTestCase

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
    'an authority without userinfo': 'https://' + 'a' * size + ' @',
    'authorities without userinfo': 'a://b:c' * (size // 7) + ' @',
    'scheme marks only': '://' * (size // 3) + ' @',
    'at signs only': '@' * size,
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


class SensitiveNameTests(unittest.TestCase):

    def test_names_that_hold_a_sensitive_word_anywhere(self):
        for name in ('password', 'db_password', 'X-Auth-Token', 'apiKey', 'SESSIONID', 'csrfmiddlewaretoken', 'ssn'):
            self.assertTrue(capture.is_sensitive(name), name)

    def test_otp_and_pin_count_as_a_whole_part_of_a_name_and_not_inside_a_word(self):
        for name in ('otp', 'OTP', 'otp_code', 'sms-otp', 'pin', 'Pin', 'user_pin', 'card[pin]', 'userPin', 'otpCode',
                     'login.otp'):
            self.assertTrue(capture.is_sensitive(name), name)
        for name in ('shipping', 'ping', 'opinion', 'mapping', 'spinner', 'pinned', 'robotpath', 'typing'):
            self.assertFalse(capture.is_sensitive(name), name)

    def test_code_counts_only_as_the_whole_name(self):
        for name in ('code', 'Code', 'CODE'):
            self.assertTrue(capture.is_sensitive(name), name)
        for name in ('status_code', 'postcode', 'zip_code', 'country_code', 'error-code', 'exit_code', 'encoded',
                     'code_review'):
            self.assertFalse(capture.is_sensitive(name), name)

    def test_names_that_are_not_sensitive(self):
        for name in ('email', 'phone', 'q', 'page', 'amount', 'User-Agent', '', 'state'):
            self.assertFalse(capture.is_sensitive(name), name)


class QueryStringTests(unittest.TestCase):

    def test_the_values_of_sensitive_parameters_are_replaced_and_everything_else_is_kept(self):
        query = ('token=t-1&password=pw&api_key=k-1&code=c-1&otp=123456&pin=4321&ssn=078-05-1120'
                 '&email=ada%40example.test&phone=555-0100&q=red+shoes&page=2')
        self.assertEqual(web.filtered_query(query),
                         'token=[Filtered]&password=[Filtered]&api_key=[Filtered]&code=[Filtered]&otp=[Filtered]'
                         '&pin=[Filtered]&ssn=[Filtered]&email=ada%40example.test&phone=555-0100&q=red+shoes&page=2')

    def test_names_are_read_decoded_and_parameters_can_be_split_by_a_semicolon(self):
        for query, expected in (
                ('user%5Bpassword%5D=pw&user%5Bname%5D=ada', 'user%5Bpassword%5D=[Filtered]&user%5Bname%5D=ada'),
                ('pass%77ord=pw', 'pass%77ord=[Filtered]'),
                ('a=1;token=t-1;b=2', 'a=1;token=[Filtered];b=2'),
                ('Access_Token=t-1', 'Access_Token=[Filtered]'),
                ('status_code=500&postcode=1234&shipping=fast', 'status_code=500&postcode=1234&shipping=fast'),
        ):
            self.assertEqual(web.filtered_query(query), expected)

    def test_a_credential_inside_the_value_of_another_parameter_is_replaced(self):
        for query, expected in (
                ('next=/cb?token=t-1&page=2', 'next=/cb?token=[Filtered]&page=2'),
                ('next=%2Fcb%3Ftoken%3Dt-1&page=2', 'next=[Filtered]&page=2'),
                ('next=%2Fcb%3Fpage%3D2', 'next=%2Fcb%3Fpage%3D2'),
        ):
            self.assertEqual(web.filtered_query(query), expected)

    def test_parameters_without_a_value_and_empty_queries_are_left_alone(self):
        for query in ('', 'flag', 'token', 'token=', 'a=1&&b=2', '=x', 'debug&verbose'):
            self.assertEqual(web.filtered_query(query), query)
        self.assertIsNone(web.filtered_query(None))

    def test_the_request_block_holds_the_filtered_query_string(self):
        request = web.request('https://shop.test/cb', 'GET', 'code=c-1&state=xyz&otp=123456', [])
        self.assertEqual(request['query_string'], 'code=[Filtered]&state=xyz&otp=[Filtered]')


class UrlTests(unittest.TestCase):

    def test_userinfo_and_fragment_are_removed_and_the_query_is_filtered(self):
        for url, expected in (
                ('https://shop.test/orders/42', 'https://shop.test/orders/42'),
                ('https://ada:hunter2@shop.test/orders/42', 'https://shop.test/orders/42'),
                ('https://ada@shop.test:8443/orders', 'https://shop.test:8443/orders'),
                ('http://a:b@c:d@shop.test/x', 'http://shop.test/x'),
                ('https://ada:hunter2@shop.test', 'https://shop.test'),
                ('https://shop.test/orders#access_token=t-1', 'https://shop.test/orders'),
                ('https://ada:pw@shop.test/cb?code=c-1&page=2#frag', 'https://shop.test/cb?code=[Filtered]&page=2'),
                ('/cb?token=t-1&page=2#frag', '/cb?token=[Filtered]&page=2'),
                ('https://shop.test/mail/ada@example.test', 'https://shop.test/mail/ada@example.test'),
                ('', ''),
        ):
            self.assertEqual(web.filtered_url(url), expected)
        self.assertIsNone(web.filtered_url(None))

    def test_a_fragment_is_cut_from_a_query_string(self):
        self.assertEqual(web.filtered_query('page=2&q=shoes#access_token=t-1'), 'page=2&q=shoes')

    def test_the_path_of_an_absolute_form_request_target(self):
        for path, expected in (
                ('/orders/42', '/orders/42'),
                ('http://ada:hunter2@shop.test/orders/42', '/orders/42'),
                ('https://shop.test', '/'),
                ('http://shop.test/a#frag', '/a'),
                ('*', '*'),
                ('', ''),
        ):
            self.assertEqual(web.path_only(path), expected)

    def test_the_request_block_has_no_userinfo_in_the_url_or_the_host_header(self):
        request = web.request('http://ada:hunter2@shop.test/orders/42', 'GET', 'page=2#frag',
                              [('Host', 'ada:hunter2@shop.test'), ('Accept', '*/*')])
        self.assertEqual((request['url'], request['query_string'], request['headers']),
                         ('http://shop.test/orders/42', 'page=2', {'Host': 'shop.test', 'Accept': '*/*'}))


class HeaderTests(unittest.TestCase):

    def test_a_header_whose_value_is_a_url_goes_through_the_url_filter(self):
        sent = web.headers([
            ('Referer', 'https://ref.test/page?token=t-1&page=2#access_token=t-2'),
            ('Origin', 'https://shop.test'),
            ('X-Original-Url', 'https://cbuser:hunter2@cb.test/cb?code=c-1&state=xyz'),
            ('X-Forwarded-Uri', '/cb?otp=123456&next=%2Fhome'),
            ('X-Rewrite-Url', '/plain/path'),
            ('Link', '<https://ada:hunter2@shop.test/next?token=t-3>; rel="next"'),
            ('User-Agent', 'Mozilla/5.0 (compatible; bot/2.1; +http://www.bot.test/bot.html)'),
            ('Accept', '*/*'),
        ])
        self.assertEqual(sent, {
            'Referer': 'https://ref.test/page?token=[Filtered]&page=2',
            'Origin': 'https://shop.test',
            'X-Original-Url': 'https://cb.test/cb?code=[Filtered]&state=xyz',
            'X-Forwarded-Uri': '/cb?otp=[Filtered]&next=%2Fhome',
            'X-Rewrite-Url': '/plain/path',
            # a value runs to the next quote, "&", ",", ";", brace or space, so the ">" goes with it
            'Link': '<https://[Filtered]@shop.test/next?token=[Filtered]; rel="next"',
            'User-Agent': 'Mozilla/5.0 (compatible; bot/2.1; +http://www.bot.test/bot.html)',
            'Accept': '*/*',
        })

    def test_headers_filtered_by_name_stay_filtered(self):
        sent = web.headers([('Authorization', 'Bearer abcdefgh12345678'), ('X-Auth-Url', 'https://a:b@c.test/'),
                            ('X-Forwarded-For', '203.0.113.9')])
        self.assertEqual(set(sent.values()), {'[Filtered]'})


class ScrubTextTests(unittest.TestCase):

    def test_code_is_replaced_in_a_query_string_and_not_in_a_sentence(self):
        for text, expected in (
                ('GET /cb?code=c-1&state=xyz', 'GET /cb?code=[Filtered]&state=xyz'),
                ('state=xyz&code=c-1', 'state=xyz&code=[Filtered]'),
                ('code=c-1&state=xyz', 'code=[Filtered]&state=xyz'),
                ('otp=123456 was rejected', 'otp=[Filtered] was rejected'),
                ('pin: 4321', 'pin: [Filtered]'),
        ):
            self.assertEqual(capture.scrub_text(text), expected)
        for text in ('exited with code: 1', 'unexpected status code=502', 'error code = E1001', 'zip_code=12345',
                     'shipping=fast'):
            self.assertEqual(capture.scrub_text(text), text)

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
        self.assertEqual(len(timings), 14)

    def test_userinfo_of_a_url_is_replaced(self):
        for text, expected in (
                ('postgres://dbuser:hunter2@db.test/app', 'postgres://[Filtered]@db.test/app'),
                ('redis://:hunter2@cache:6379/0 timed out', 'redis://[Filtered]@cache:6379/0 timed out'),
                ('GET https://ada@shop.test/x and https://b:c@d.test', 'GET https://[Filtered]@shop.test/x and https://[Filtered]@d.test'),
        ):
            self.assertEqual(capture.scrub_text(text), expected)
        for text in ('https://shop.test/@ada', 'https://shop.test/mail?to=ada@example.test', 'ada@example.test',
                     'see http://docs.test/a/b', 'a://b'):
            self.assertEqual(capture.scrub_text(text), text)


SECRETS = ('tok-12345', 'abcdefgh12345678', 'hunter2')
WITH_SECRETS = ('charge failed: token=tok-12345 with Bearer abcdefgh12345678 at https://ada:hunter2@db.test/pay '
                'for ada@example.test from 203.0.113.9')
SCRUBBED = ('charge failed: token=[Filtered] with [Filtered] at https://[Filtered]@db.test/pay '
            'for ada@example.test from 203.0.113.9')


class EventTextTests(CaptureTestCase):
    """Credentials in the text of an event are replaced before it is sent. E-mail and IP addresses stay."""

    def assert_no_secrets(self, event):
        found = [(path, value) for path, value in _leaves(event) for secret in SECRETS
                 if secret in str(value) and 'context' not in path]
        self.assertEqual(found, [])

    def test_exception_values_of_the_whole_chain_are_scrubbed(self):
        try:
            try:
                raise KeyError('password=hunter2')
            except KeyError as cause:
                raise ValueError(WITH_SECRETS) from cause
        except ValueError as e:
            cronitor.capture_exception(e)
        event = self.only_event()
        self.assertEqual([value['value'] for value in event['exception']['values']],
                         ["'password=[Filtered]'", SCRUBBED])
        self.assert_no_secrets(event)

    def test_message_text_is_scrubbed(self):
        cronitor.capture_message(WITH_SECRETS)
        event = self.only_event()
        self.assertEqual(event['message'], {'formatted': SCRUBBED})
        self.assert_no_secrets(event)

    def test_breadcrumb_messages_are_scrubbed(self):
        with cronitor.scope.isolated():
            cronitor.add_breadcrumb(message=WITH_SECRETS, category='payments')
            cronitor.add_breadcrumb(message='cache warmed', data={'keys': 3})
            cronitor.add_breadcrumb(category='no message')
            cronitor.capture_message('checkout failed')
        event = self.only_event()
        self.assertEqual([crumb.get('message') for crumb in event['breadcrumbs']['values']],
                         [SCRUBBED, 'cache warmed', None])
        self.assertEqual(event['breadcrumbs']['values'][1]['data'], {'keys': 3})
        self.assert_no_secrets(event)

    def test_events_and_breadcrumbs_made_from_log_records_are_scrubbed(self):
        log = logging.getLogger('app.payments')
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False), \
                cronitor.scope.isolated():
            integrations._install_logging()
            log.info('calling the gateway with Bearer abcdefgh12345678')
            log.error('charge of %s for %s failed: token=%s, retry %d', 'ord_3', 'ada@example.test', 'tok-12345', 2)
            log.error('refused by %s', 'https://ada:hunter2@db.test/pay')
            log.error(WITH_SECRETS)
        first, second, third = self.flushed_events()
        self.assertEqual(first['logentry'], {
            'message': 'charge of %s for %s failed: token=[Filtered], retry %d',
            'params': ['ord_3', 'ada@example.test', '[Filtered]', 2],
            'formatted': 'charge of ord_3 for ada@example.test failed: token=[Filtered], retry 2'})
        self.assertEqual(first['message'], {'formatted': first['logentry']['formatted']})
        self.assertEqual(second['logentry'], {'message': 'refused by %s', 'params': ['https://[Filtered]@db.test/pay'],
                                              'formatted': 'refused by https://[Filtered]@db.test/pay'})
        self.assertEqual(third['logentry'], {'message': SCRUBBED, 'params': [], 'formatted': SCRUBBED})
        self.assertEqual([crumb['message'] for crumb in third['breadcrumbs']['values']],
                         ['calling the gateway with [Filtered]', first['logentry']['formatted'],
                          second['logentry']['formatted']])
        for event in (first, second, third):
            self.assert_no_secrets(event)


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
