"""The filters that keep credentials out of events: by name, and inside text."""
import json
import logging
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import monitorio
from monitorio import capture, integrations, web
from monitorio.tests.test_capture import CaptureTestCase

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOSTILE_SIZE = 100 * 1000
# Seconds for one pattern on HOSTILE_SIZE characters. A linear pattern needs a few milliseconds.
TIME_BOUND = 1.0
# A pattern that is not linear does not come back on this size: the interpreter is stopped and the test fails.
GIVE_UP_AFTER = 60

TIMING_SCRIPT = r'''
import json, sys, time
import monitorio
from monitorio import capture, web

size = int(sys.argv[1])
function = FUNCTION
inputs = INPUTS
timings = {}
for name, text in inputs.items():
    assert len(text) >= size - 10, name
    start = time.perf_counter()
    function(text)
    timings[name] = time.perf_counter() - start
print(json.dumps(timings))
'''

SCRUB_TEXT_INPUTS = '''{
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
}'''

URL_INPUTS = '''{
    # each ends with a URL, or a text without "://" is not searched for URLs at all
    'letters only': 'a' * size + ' x://y',
    'scheme characters only': 'a+.-' * (size // 4) + ' x://y',
    'schemes without a url': 'http:/' * (size // 6) + ' x://y',
    'urls without a query': 'http://a ' * (size // 9),
    'one url of question marks': 'http://a/' + '?' * size,
    'one url of separators': 'http://a/?' + '&;' * (size // 2),
    'one url of empty parameters': 'http://a/?' + '=&' * (size // 2),
    'one url of percent signs': 'http://a/?a=' + '%' * size,
    'one url of fragments': 'http://a/' + '#' * size,
    'nested urls': 'http://a/?u=' * (size // 12),
}'''


ADDRESS_INPUTS = '''{
    'letters only': 'a' * size,
    'a long local part without a domain': 'a.' * (size // 2) + '@',
    'local parts without a domain': 'a@' * (size // 2),
    'a domain without an ending': 'a@' + 'b.' * (size // 2),
    'domains without an ending': 'a@b.' * (size // 4),
    'at signs only': '@' * size,
    'dots only': '.' * size,
    'dotted numbers without an end': '1.' * (size // 2),
    'three part numbers': '1.2.3 ' * (size // 6),
    'colons only': ':' * size,
    'groups of one digit': '1:' * (size // 2),
    'groups of letters': 'ab:' * (size // 3),
    'double colons': 'a::' * (size // 3),
    'hex digits only': 'f' * size,
}'''


SQL_INPUTS = '''{
    'opening quotes': "'a" * (size // 2),
    'quotes only': "'" * size + 'x',
    'escaped quotes': "'" + (chr(92) + "'") * (size // 2),
    'backslashes': "'" + chr(92) * size,
    'double quotes only': '"' * size + 'x',
    'double quotes and words': 'a"' * (size // 2),
    'backticks only': '`' * size + 'x',
    'digits then a letter': '1' * size + 'a',
    'dotted digits': '1.' * (size // 2),
    'exponents': '1e+' * (size // 3),
    'dashes only': '-' * size,
    'comment openers': '/*' * (size // 2),
    'a comment of stars': '/* ' + '*' * size,
    'a comment of slashes': '/*' + '/ ' * (size // 2),
    'dollar tags that never close': ' '.join('$t%d$' % n for n in range(size // 5)),
    'dollar signs only': '$' * size,
    'a dollar tag and its prefixes': '$' + 'a' * 50 + '$' + ('$' + 'a' * 49 + ' ') * (size // 51),
    'hash signs': '#' * size,
    'words and one quote': 'a ' * (size // 2) + '"',
    'colons and digits': ':1' * (size // 2),
    'the letter q': 'q' * size + "'",
    'a string that does not end': "'" + 'a' * size,
    'a string in double quotes that does not end': '"' + 'a' * size,
    'a quoted name that does not end': '`' + 'a' * size,
    'a comment that does not end': '/*' + 'a' * size,
    'the letters n and q': 'nq ' * (size // 3),
}'''


def hostile_timings(function, inputs):
    """Seconds that ``function`` takes on each of ``inputs``, both given as source text, in an interpreter
    of its own: a pattern that is not linear would not come back."""
    script = TIMING_SCRIPT.replace('FUNCTION', function).replace('INPUTS', inputs)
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


class WithPii(unittest.TestCase):

    def setUp(self):
        option = patch.object(monitorio, 'send_default_pii', True)
        option.start()
        self.addCleanup(option.stop)


class QueryWithoutPiiTests(unittest.TestCase):
    """Without send_default_pii no value of the query string leaves the machine."""

    def test_every_parameter_keeps_its_name_and_loses_its_value(self):
        for query, expected in (
                ('email=ada%40example.test&page=2&q=red+shoes', 'email=[Filtered]&page=[Filtered]&q=[Filtered]'),
                ('token=t-1&phone=555-0100', 'token=[Filtered]&phone=[Filtered]'),
                ('a=1;b=2', 'a=[Filtered];b=[Filtered]'),
                ('ids%5B%5D=7&ids%5B%5D=8', 'ids%5B%5D=[Filtered]&ids%5B%5D=[Filtered]'),
                ('next=/cb?page=2', 'next=[Filtered]'),
                ('page=2#frag', 'page=[Filtered]'),
        ):
            self.assertEqual(web.filtered_query(query), expected)

    def test_a_parameter_without_a_value_stays(self):
        for query in ('', 'flag', 'flag&debug', 'a=', 'a=&b', '=', '&&'):
            self.assertEqual(web.filtered_query(query), query)
        self.assertEqual(web.filtered_query('flag&page=2&empty='), 'flag&page=[Filtered]&empty=')
        self.assertIsNone(web.filtered_query(None))

    def test_the_request_block_and_url_valued_headers_hold_no_query_value(self):
        request = web.request('https://shop.test/search', 'GET', 'q=red+shoes&email=ada%40example.test&flag', [
            ('Referer', 'https://ref.test/list?customer=ada%40example.test&page=2#top'),
            ('X-Forwarded-Uri', '/search?q=red+shoes'),
            ('Link', '<https://shop.test/list?page=3>; rel="next", <https://ada:pw@shop.test/list?page=1>; rel="prev"'),
            ('Origin', 'https://shop.test'),
        ])
        self.assertEqual(request['query_string'], 'q=[Filtered]&email=[Filtered]&flag')
        self.assertEqual(request['headers'], {
            'Referer': 'https://ref.test/list?customer=[Filtered]&page=[Filtered]',
            'X-Forwarded-Uri': '/search?q=[Filtered]',
            'Link': '<https://shop.test/list?page=[Filtered]>; rel="next", <https://shop.test/list?page=[Filtered]>; rel="prev"',
            'Origin': 'https://shop.test',
        })
        self.assertEqual(request['url'], 'https://shop.test/search')

    def test_the_url_filter_is_linear_on_100_kb_of_hostile_text(self):
        for function in ('web.filtered_url', 'web.filtered_query', 'web._header_value'):
            timings = hostile_timings(function, URL_INPUTS)
            self.assertEqual({name: seconds for name, seconds in timings.items() if seconds > TIME_BOUND}, {}, function)
            self.assertEqual(len(timings), 10)
        with_pii = 'lambda text: (setattr(monitorio, "send_default_pii", True), web._header_value(text))'
        timings = hostile_timings(with_pii, URL_INPUTS)
        self.assertEqual({name: seconds for name, seconds in timings.items() if seconds > TIME_BOUND}, {})


class QueryStringTests(WithPii):
    """With send_default_pii the values are sent, except those of parameters with a sensitive name."""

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


class UrlTests(WithPii):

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


class HeaderTests(WithPii):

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
            'Link': '<https://shop.test/next?token=[Filtered]>; rel="next"',
            'User-Agent': 'Mozilla/5.0 (compatible; bot/2.1; +http://www.bot.test/bot.html)',
            'Accept': '*/*',
        })

    def test_headers_filtered_by_name_stay_filtered(self):
        sent = web.headers([('Authorization', 'Bearer abcdefgh12345678'), ('X-Auth-Url', 'https://a:b@c.test/'),
                            ('Cookie', 'sessionid=abc')])
        self.assertEqual(set(sent.values()), {'[Filtered]'})


class MaskAddressesTests(unittest.TestCase):
    """E-mail and IP addresses, which are masked in text that comes from the application's log."""

    def test_email_and_ip_addresses_are_replaced(self):
        for text, expected in (
                ('mail to ada@example.test failed', 'mail to [Filtered] failed'),
                ('<ada.lovelace+news@mail.example.co.uk>', '<[Filtered]>'),
                ('user=ada@example.test ip=10.0.0.7', 'user=[Filtered] ip=[Filtered]'),
                ('login from 203.0.113.9', 'login from [Filtered]'),
                ('login from 203.0.113.9.', 'login from [Filtered].'),
                ('peer 203.0.113.9:443 closed', 'peer [Filtered]:443 closed'),
                ('"203.0.113.9, 198.51.100.7"', '"[Filtered], [Filtered]"'),
                ('Chrome/120.0.0.0', 'Chrome/[Filtered]'),       # a four-part number: accepted
                ('link-local fe80::1 answered', 'link-local [Filtered] answered'),
                ('2001:db8::8a2e:370:7334', '[Filtered]'),
                ('2001:0db8:85a3:0000:0000:8a2e:0370:7334', '[Filtered]'),
                ('listening on [::1]:8080', 'listening on [[Filtered]]:8080'),
                ('bound to ::1', 'bound to [Filtered]'),
                ('ab:cd::ef', '[Filtered]'),                     # three groups
                ('2001:db8::', '[Filtered]'),
        ):
            self.assertEqual(capture.mask_addresses(text), expected)

    def test_what_is_not_an_address_is_not_changed(self):
        for text in ('12:34:56', '2026-12-10 12:34:56,789 INFO', 'Foo::Bar', 'ActiveRecord::Base', 'Dead::Beef',
                     '1.2.3', 'monitorio 4.12.0', '1.2.3.4.5', 'user@', '@host', 'ada@ example.test', '@property',
                     'lodash@4.17.21', 'git@github', 'a::b::c', 'f64::MAX', 'std::vector<int>', '::', 'x::1y',
                     'aa:bb:cc:dd:ee:ff', 'ratio 1:2', 'monitorio.capture:42', 'order 1234 of 5678', '',
                     'File "app.py", line 3, in <module>'):
            self.assertEqual(capture.mask_addresses(text), text)

    def test_the_patterns_are_linear_on_100_kb_of_hostile_text(self):
        timings = hostile_timings('capture.mask_addresses', ADDRESS_INPUTS)
        self.assertEqual({name: seconds for name, seconds in timings.items() if seconds > TIME_BOUND}, {})
        self.assertEqual(len(timings), 14)


class LogAddressTests(CaptureTestCase):
    """Without send_default_pii, e-mail and IP addresses in text from the application's log are masked."""

    ADDRESSES = ('ada@example.test', '203.0.113.9', 'fe80::1')

    def log_three_lines(self):
        log = logging.getLogger('app.accounts')
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False), \
                monitorio.scope.isolated():
            integrations._install_logging()
            log.info('sign-in of ada@example.test from 203.0.113.9')
            log.error('could not mail %s (attempt %d, relay %s)', 'ada@example.test', 3, 'fe80::1')
            try:
                raise ValueError('no mailbox ada@example.test')
            except ValueError:
                log.exception('bounce for ada@example.test')
        return self.flushed_events()

    def test_log_breadcrumbs_and_events_made_from_log_records_are_masked(self):
        message, exception = self.log_three_lines()
        self.assertEqual(message['logentry'], {
            'message': 'could not mail %s (attempt %d, relay %s)', 'params': ['[Filtered]', 3, '[Filtered]'],
            'formatted': 'could not mail [Filtered] (attempt 3, relay [Filtered])'})
        self.assertEqual(message['message'], {'formatted': 'could not mail [Filtered] (attempt 3, relay [Filtered])'})
        self.assertEqual([crumb['message'] for crumb in exception['breadcrumbs']['values']],
                         ['sign-in of [Filtered] from [Filtered]', 'could not mail [Filtered] (attempt 3, relay [Filtered])'])
        self.assertEqual(exception['logentry']['formatted'], 'bounce for [Filtered]')
        # the exception itself is not log text: the application raised it with this message
        self.assertEqual(exception['exception']['values'][-1]['value'], 'no mailbox ada@example.test')
        for address in self.ADDRESSES:
            self.assertEqual(_found(message, address), [])

    def test_nothing_is_masked_with_send_default_pii(self):
        monitorio.send_default_pii = True
        message, exception = self.log_three_lines()
        self.assertEqual(message['logentry'], {
            'message': 'could not mail %s (attempt %d, relay %s)', 'params': ['ada@example.test', 3, 'fe80::1'],
            'formatted': 'could not mail ada@example.test (attempt 3, relay fe80::1)'})
        self.assertEqual(exception['breadcrumbs']['values'][0]['message'],
                         'sign-in of ada@example.test from 203.0.113.9')

    def test_an_address_cut_in_half_at_the_end_of_a_long_log_line_is_not_sent(self):
        log = logging.getLogger('app.accounts')
        line = 'x' * 980 + ' mail for ada@example.test'       # a breadcrumb message is cut after 1000 characters
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False), \
                monitorio.scope.isolated():
            integrations._install_logging()
            log.info(line)
            monitorio.capture_message('after')
        self.assertEqual(self.only_event()['breadcrumbs']['values'][0]['message'], 'x' * 980 + ' mail for ')

    def test_text_the_application_sends_itself_is_not_masked(self):
        with monitorio.scope.isolated():
            monitorio.set_user({'email': 'ada@example.test', 'ip_address': '203.0.113.9'})
            monitorio.add_breadcrumb(message='picked relay fe80::1 for ada@example.test', category='mail')
            monitorio.capture_message('bounce for ada@example.test from 203.0.113.9',
                                     tags={'relay': 'fe80::1'}, extra={'to': 'ada@example.test'})
            try:
                raise ValueError('no mailbox ada@example.test at 203.0.113.9')
            except ValueError as e:
                monitorio.capture_exception(e)
        message, exception = self.flushed_events()
        self.assertEqual(message['message'], {'formatted': 'bounce for ada@example.test from 203.0.113.9'})
        self.assertEqual((message['tags'], message['extra'], message['user']),
                         ({'relay': 'fe80::1'}, {'to': 'ada@example.test'},
                          {'email': 'ada@example.test', 'ip_address': '203.0.113.9'}))
        self.assertEqual(message['breadcrumbs']['values'][0]['message'], 'picked relay fe80::1 for ada@example.test')
        self.assertEqual(exception['exception']['values'][0]['value'], 'no mailbox ada@example.test at 203.0.113.9')


class SqlLiteralTests(unittest.TestCase):
    """The SQL text of a query breadcrumb is sent without its literal values."""

    def test_string_and_numeric_literals_become_question_marks(self):
        for sql, expected in (
                ("SELECT * FROM users WHERE email = 'ada@example.test' AND age > 30",
                 'SELECT * FROM users WHERE email = ? AND age > ?'),
                ("INSERT INTO t (a, b, c) VALUES ('x', 1.5, -2e10), ('y', .5, 0x1F), (1e-5, 1E+3, 7)",
                 'INSERT INTO t (a, b, c) VALUES (?, ?, -?), (?, ?, ?), (?, ?, ?)'),
                ('SELECT (1) AS "a" FROM "auth_user" LIMIT 21 OFFSET 40',
                 'SELECT (?) AS "a" FROM "auth_user" LIMIT ? OFFSET ?'),
                ("UPDATE t SET note = 'two\nlines' WHERE id = 7", 'UPDATE t SET note = ? WHERE id = ?'),
                ("SELECT N'x', X'1F', DATE '2026-12-10', INTERVAL '1 day'", 'SELECT N?, X?, DATE ?, INTERVAL ?'),
                ('SELECT a[1:2], ARRAY[1,2] FROM t', 'SELECT a[?:?], ARRAY[?,?] FROM t'),
        ):
            self.assertEqual(capture.sql_without_literals(sql), expected)

    def test_a_doubled_quote_is_part_of_the_literal(self):
        self.assertEqual(capture.sql_without_literals("SELECT 'it''s', 'a''', '', 'x' FROM t"), 'SELECT ?, ?, ?, ? FROM t')

    def test_a_literal_that_does_not_end_takes_the_rest_of_the_statement(self):
        self.assertEqual(capture.sql_without_literals("SELECT a FROM t WHERE b = 'unfinished AND c = 1"),
                         'SELECT a FROM t WHERE b = ?')

    def test_a_quote_after_a_backslash_ends_the_literal_or_not_so_the_rest_of_the_statement_is_replaced(self):
        # MySQL reads \' as a quote inside the literal, PostgreSQL and SQLite as its end: both are covered
        for sql in (r"SELECT 'it\'s', 'next' FROM t WHERE a = 1", r"SELECT 'C:\', 'next' FROM t WHERE a = 1",
                    r"SELECT E'it\'s', 'next' FROM t WHERE a = 1"):
            for vendor in (None, 'mysql', 'postgresql', 'sqlite'):
                scrubbed = capture.sql_without_literals(sql, vendor)
                self.assertEqual(scrubbed, 'SELECT E?' if ' E' in sql else 'SELECT ?')
        # a backslash that is itself escaped, or stands before another character, leaves no doubt
        self.assertEqual(capture.sql_without_literals(r"SELECT 'C:\\', 'a\nb', 'next' FROM t"), 'SELECT ?, ?, ? FROM t')

    def test_identifiers_keywords_and_placeholders_are_kept(self):
        for sql in ('SELECT "t1"."col2", t3.c4 FROM "t1" INNER JOIN t3 ON ("t1"."id" = t3.t1_id)',
                    'SELECT `user2`.`first_name1` FROM `user2` WHERE `user2`.`id` = %s',
                    'SELECT a FROM b WHERE c = %s AND d IN (%s, %s) AND e = %(name1)s',
                    'SELECT a FROM b WHERE c = ? AND d = ?1 AND e = :name AND f = :1 AND g = $1 AND h = @p1',
                    'SELECT "it\'s a ""column""" FROM "x"', 'SELECT a::int4, b::varchar FROM utf8mb4_t',
                    'SAVEPOINT "s140_x1"', 'BEGIN', ''):
            for vendor in (None, 'postgresql', 'sqlite', 'oracle'):
                self.assertEqual(capture.sql_without_literals(sql, vendor), sql)

    def test_a_quote_in_a_comment_does_not_hide_the_literal_after_it(self):
        for sql, expected in (
                ("SELECT 1 -- don't\nFROM t WHERE a = 'secret'", "SELECT ? -- don't\nFROM t WHERE a = ?"),
                ("SELECT /* it's 'x' */ a FROM t WHERE b = 'secret'", "SELECT /* it's 'x' */ a FROM t WHERE b = ?"),
                # a comment that does not end, or that holds another one (PostgreSQL nests them, MySQL does not)
                ("SELECT a /* never closed 'x", 'SELECT a ?'),
                ("SELECT a /* one /* two */ don't */ FROM t WHERE b = 'secret'", 'SELECT a ?'),
        ):
            for vendor in (None, 'mysql', 'postgresql'):
                self.assertEqual(capture.sql_without_literals(sql, vendor), expected)

    def test_a_double_quote_is_a_string_in_mysql_and_a_name_elsewhere(self):
        sql = 'SELECT "ada@example.test", `name` FROM "t" WHERE a = "it\\"s"'
        self.assertEqual(capture.sql_without_literals('SELECT "ada", `n` FROM t WHERE a = "b""c"', 'mysql'),
                         'SELECT ?, `n` FROM t WHERE a = ?')
        self.assertEqual(capture.sql_without_literals(sql, 'mysql'), 'SELECT ?, `name` FROM ? WHERE a = ?')
        self.assertEqual(capture.sql_without_literals('SELECT "ada", `n` FROM t WHERE a = "b""c"', 'postgresql'),
                         'SELECT "ada", `n` FROM t WHERE a = "b""c"')
        # a name that does not end is not sent
        self.assertEqual(capture.sql_without_literals('SELECT "unfinished FROM t WHERE a = 1'), 'SELECT ?')
        self.assertEqual(capture.sql_without_literals('SELECT `unfinished FROM t WHERE a = 1', 'mysql'), 'SELECT ?')

    def test_comments_of_mysql(self):
        literal = capture.sql_without_literals
        # "#" starts a comment in MySQL and is an operator in PostgreSQL
        self.assertEqual(literal("SELECT 2 # don't\nFROM t WHERE a = 'secret'", 'mysql'), "SELECT ? # don't\nFROM t WHERE a = ?")
        self.assertEqual(literal("SELECT d #> '{a,b}' FROM t WHERE a = 'secret'", 'postgresql'), 'SELECT d #> ? FROM t WHERE a = ?')
        # "--" starts a comment in MySQL only before a space
        self.assertEqual(literal('SELECT 5--3, 4 -- 3', 'mysql'), 'SELECT ?--?, ? -- 3')
        self.assertEqual(literal('SELECT 5--3, 4', 'postgresql'), 'SELECT ?--3, 4')
        # /*! ... */ is run by MySQL: it is statement text, not a comment
        self.assertEqual(literal("SELECT /*!50001 'x', */ 5 FROM t", 'mysql'), 'SELECT /*!? ?, */ ? FROM t')

    def test_dollar_quoted_strings_of_postgresql(self):
        literal = capture.sql_without_literals
        self.assertEqual(literal("SELECT $$it's$$, $tag$a $$ b$tag$, $1, 'x' FROM t", 'postgresql'), 'SELECT ?, ?, $1, ? FROM t')
        self.assertEqual(literal('SELECT $$never closed FROM t', 'postgresql'), 'SELECT ?')
        self.assertEqual(literal('SELECT a$b$c, $1 FROM t', 'postgresql'), 'SELECT a$b$c, $1 FROM t')

    def test_the_alternative_quoting_of_oracle_takes_the_rest_of_the_statement(self):
        literal = capture.sql_without_literals
        self.assertEqual(literal("SELECT a, q'[it's]', 'next' FROM dual WHERE b = 1", 'oracle'), 'SELECT a, ?')
        self.assertEqual(literal("SELECT a, Nq'!it's!' FROM dual", 'oracle'), 'SELECT a, ?')
        self.assertEqual(literal("SELECT q, nq, faq FROM seq WHERE q = 'x' AND faq = 2", 'oracle'),
                         'SELECT q, nq, faq FROM seq WHERE q = ? AND faq = ?')

    def test_the_patterns_are_linear_on_100_kb_of_hostile_text(self):
        for vendor in ('None', '"mysql"', '"postgresql"', '"oracle"'):
            timings = hostile_timings('lambda text: capture.sql_without_literals(text, %s)' % vendor, SQL_INPUTS)
            self.assertEqual({name: seconds for name, seconds in timings.items() if seconds > TIME_BOUND}, {}, vendor)
            self.assertEqual(len(timings), 26)


class SqlBreadcrumbTests(CaptureTestCase):
    """A breadcrumb of the type "query" holds SQL: its literals are replaced when an event is built."""

    def crumbs_of_a_message(self):
        monitorio.capture_message('checked')
        return [(crumb['message'], crumb.get('data')) for crumb in self.flushed_events()[-1]['breadcrumbs']['values']]

    def test_a_query_breadcrumb_is_sent_without_literals_with_and_without_send_default_pii(self):
        for pii in (False, True):
            with patch.object(monitorio, 'send_default_pii', pii), monitorio.scope.isolated():
                monitorio.add_breadcrumb(message="SELECT * FROM users WHERE email = 'ada@example.test' AND id = 42",
                                        category='query', type='query')
                monitorio.add_breadcrumb(message="left the queue of 'ada' after 42 seconds", category='app')
                crumbs = self.crumbs_of_a_message()
            self.assertEqual(crumbs, [('SELECT * FROM users WHERE email = ? AND id = ?', None),
                                      ("left the queue of 'ada' after 42 seconds", None)])

    def test_the_database_of_the_breadcrumb_says_what_a_double_quote_means(self):
        sql = 'SELECT "name" FROM users WHERE "email" = "ada@example.test"'
        with monitorio.scope.isolated():
            for system in ('mysql', 'postgresql'):
                monitorio.add_breadcrumb(message=sql, category='query', type='query', data={'db.system': system})
            crumbs = self.crumbs_of_a_message()
        self.assertEqual(crumbs, [('SELECT ? FROM users WHERE ? = ?', {'db.system': 'mysql'}),
                                  (sql, {'db.system': 'postgresql'})])

    def test_a_statement_cut_at_the_length_limit_loses_its_unfinished_literal(self):
        sql = "SELECT * FROM t WHERE a IN (%s'ada@example.test')" % ("'x', " * 194)
        self.assertGreater(len(sql), monitorio.scope.MAX_BREADCRUMB_MESSAGE_LENGTH)
        self.assertIn("'a", sql[:monitorio.scope.MAX_BREADCRUMB_MESSAGE_LENGTH][-3:])
        with monitorio.scope.isolated():
            monitorio.add_breadcrumb(message=sql, category='query', type='query')
            crumbs = self.crumbs_of_a_message()
        self.assertEqual(crumbs, [('SELECT * FROM t WHERE a IN (%s?' % ('?, ' * 194), None)])

    def test_credentials_in_what_is_left_are_still_replaced(self):
        with monitorio.scope.isolated():
            monitorio.add_breadcrumb(message='ALTER USER bob SET password = hunter2', type='query')
            crumbs = self.crumbs_of_a_message()
        self.assertEqual(crumbs, [('ALTER USER bob SET password = [Filtered]', None)])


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
        timings = hostile_timings('capture.scrub_text', SCRUB_TEXT_INPUTS)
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
            monitorio.capture_exception(e)
        event = self.only_event()
        self.assertEqual([value['value'] for value in event['exception']['values']],
                         ["'password=[Filtered]'", SCRUBBED])
        self.assert_no_secrets(event)

    def test_message_text_is_scrubbed(self):
        monitorio.capture_message(WITH_SECRETS)
        event = self.only_event()
        self.assertEqual(event['message'], {'formatted': SCRUBBED})
        self.assert_no_secrets(event)

    def test_breadcrumb_messages_are_scrubbed(self):
        with monitorio.scope.isolated():
            monitorio.add_breadcrumb(message=WITH_SECRETS, category='payments')
            monitorio.add_breadcrumb(message='cache warmed', data={'keys': 3})
            monitorio.add_breadcrumb(category='no message')
            monitorio.capture_message('checkout failed')
        event = self.only_event()
        self.assertEqual([crumb.get('message') for crumb in event['breadcrumbs']['values']],
                         [SCRUBBED, 'cache warmed', None])
        self.assertEqual(event['breadcrumbs']['values'][1]['data'], {'keys': 3})
        self.assert_no_secrets(event)

    def test_events_and_breadcrumbs_made_from_log_records_are_scrubbed(self):
        log = logging.getLogger('app.payments')
        with patch.object(logging.Logger, 'callHandlers', logging.Logger.callHandlers), \
                patch.object(log, 'level', logging.INFO), patch.object(log, 'propagate', False), \
                monitorio.scope.isolated():
            integrations._install_logging()
            log.info('calling the gateway with Bearer abcdefgh12345678')
            log.error('charge of %s for %s failed: token=%s, retry %d', 'ord_3', 'ada@example.test', 'tok-12345', 2)
            log.error('refused by %s', 'https://ada:hunter2@db.test/pay')
            log.error(WITH_SECRETS)
        first, second, third = self.flushed_events()
        # the e-mail and IP addresses of log text are masked as well, see LogAddressTests
        self.assertEqual(first['logentry'], {
            'message': 'charge of %s for %s failed: token=[Filtered], retry %d',
            'params': ['ord_3', '[Filtered]', '[Filtered]', 2],
            'formatted': 'charge of ord_3 for [Filtered] failed: token=[Filtered], retry 2'})
        self.assertEqual(first['message'], {'formatted': first['logentry']['formatted']})
        self.assertEqual(second['logentry'], {'message': 'refused by %s', 'params': ['https://[Filtered]@db.test/pay'],
                                              'formatted': 'refused by https://[Filtered]@db.test/pay'})
        masked = SCRUBBED.replace('ada@example.test', '[Filtered]').replace('203.0.113.9', '[Filtered]')
        self.assertEqual(third['logentry'], {'message': masked, 'params': [], 'formatted': masked})
        self.assertEqual([crumb['message'] for crumb in third['breadcrumbs']['values']],
                         ['calling the gateway with [Filtered]', first['logentry']['formatted'],
                          second['logentry']['formatted']])
        for event in (first, second, third):
            self.assert_no_secrets(event)


def _found(event, needle):
    """Where ``needle`` is in ``event``. Source context is left out: it shows the literals of the test itself."""
    return [path for path, value in _leaves(event) if needle in str(value) and 'context' not in path]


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
