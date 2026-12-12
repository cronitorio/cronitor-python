"""Request data shared by the web integrations, with the PII rules applied."""
import re
from http.cookies import SimpleCookie
from urllib.parse import unquote_plus

import monitorio
from . import capture

ALWAYS_FILTERED_HEADERS = frozenset(('authorization', 'proxy-authorization', 'cookie', 'set-cookie', 'x-api-key'))
IP_HEADERS = frozenset(('x-forwarded-for', 'x-real-ip', 'forwarded', 'cf-connecting-ip', 'true-client-ip', 'x-client-ip',
                        'x-cluster-client-ip'))
MAX_BODY_FIELDS = 100
MAX_BODY_DEPTH = 10


def headers(pairs):
    """``pairs`` of (name, value) as a dict, sensitive values replaced.

    A header is filtered by its name. Any other value that is a URL or holds one (``Referer``, ``Origin``,
    ``X-Original-Url``, ``X-Forwarded-Uri``, ``Link``, whatever the name) is filtered like the request URL
    and its query string."""
    pii = monitorio.send_default_pii
    result = {}
    for name, value in pairs:
        lower = name.lower()
        if lower in ALWAYS_FILTERED_HEADERS or capture.is_sensitive(lower) or (not pii and lower in IP_HEADERS):
            result[name] = capture.FILTERED
        elif lower == 'host' and isinstance(value, str):
            # a server can fill Host from an absolute-form request target: http://user:password@host/path
            result[name] = value.rpartition('@')[2]
        else:
            result[name] = _header_value(value)
    return result


def _header_value(value):
    if not isinstance(value, str):
        return value
    if _ABSOLUTE_URL.match(value) or value.startswith('/'):
        return filtered_url(value)
    if '://' not in value:
        return value
    # URLs inside other text, as in a Link header: each URL through the URL filter, the text between them
    # through the text scrubber
    parts, done = [], 0
    for match in _URL_IN_TEXT.finditer(value):
        parts.extend((capture.scrub_text(value[done:match.start()]), filtered_url(match.group(0))))
        done = match.end()
    parts.append(capture.scrub_text(value[done:]))
    return ''.join(parts)


def scrubbed(value, depth=0):
    """``value`` with sensitive keys and card numbers replaced, at any depth."""
    if isinstance(value, dict):
        if depth >= MAX_BODY_DEPTH:
            return capture.FILTERED
        return {key: capture.FILTERED if capture.is_sensitive(key) else scrubbed(item, depth + 1)
                for key, item in list(value.items())[:MAX_BODY_FIELDS]}
    if isinstance(value, (list, tuple)):
        if depth >= MAX_BODY_DEPTH:
            return capture.FILTERED
        return [scrubbed(item, depth + 1) for item in value[:MAX_BODY_FIELDS]]
    if isinstance(value, str) and capture._is_card_number(value.strip()):
        return capture.FILTERED
    return value


_ABSOLUTE_URL = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*://')
# A scheme is only tried where no scheme character comes before it, which keeps the pattern linear.
_URL_IN_TEXT = re.compile(r'''(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^\s<>"']+''')
_QUERY_SEPARATOR = re.compile('([&;])')


def filtered_url(url):
    """``url`` without userinfo and without fragment, and with its query string filtered like the request's."""
    if not url or not isinstance(url, str):
        return url
    base, mark, query = url.split('#', 1)[0].partition('?')
    scheme, separator, rest = base.partition('://')
    if separator:
        authority, slash, path = rest.partition('/')
        base = scheme + separator + authority.rpartition('@')[2] + slash + path
    return base + mark + filtered_query(query)


def path_only(path):
    """``path`` itself, or only its path when it is a whole URL. A server hands an absolute-form request
    target (``GET http://user:password@host/path HTTP/1.1``) on as the path."""
    if not isinstance(path, str) or not _ABSOLUTE_URL.match(path):
        return path
    rest = path.split('://', 1)[1]
    for mark in '#?':
        rest = rest.split(mark, 1)[0]
    return '/' + rest.partition('/')[2]


def filtered_query(query):
    """``query`` as it may be sent: the names and the order of the parameters, and not every value.

    Without ``send_default_pii`` no value is sent: ``email=[Filtered]&page=[Filtered]``. What a visitor
    searched for, an e-mail address in a link, an id: a query string is personal data more often than not.
    A parameter without a value (``?flag``) stays as it is.

    With ``send_default_pii`` the values are sent, except those of parameters with a sensitive name. A
    credential inside another value, as in ``next=/cb?token=...``, is replaced too; when it only shows
    after decoding, the whole value is.

    A fragment is cut: it is not part of a query string, and an absolute-form request target can carry one.
    """
    if not query or not isinstance(query, str):
        return query
    pii = monitorio.send_default_pii
    pieces = _QUERY_SEPARATOR.split(query.split('#', 1)[0])
    for index in range(0, len(pieces), 2):
        name, equals, value = pieces[index].partition('=')
        if not value:
            continue
        if not pii or capture.is_sensitive(_decoded(name)):
            value = capture.FILTERED
        else:
            decoded = _decoded(value)
            if decoded == value:
                value = capture.scrub_text(value)
            elif capture.scrub_text(decoded) != decoded:
                value = capture.FILTERED
        pieces[index] = name + equals + value
    return ''.join(pieces)


def _decoded(text):
    try:
        return unquote_plus(text)
    except Exception:
        return text


def cookies(header):
    jar = SimpleCookie()
    try:
        jar.load(header or '')
    except Exception:
        return {}
    return scrubbed({name: morsel.value for name, morsel in jar.items()})


_IDENTITY_FIELDS = ('id', 'username', 'email')


def client_ip(forwarded_for, remote_addr):
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()
    return remote_addr or None


def request(url, method, query_string, header_pairs, cookie_header=None, remote_addr=None, env=None,
            cookie_values=None):
    """The event ``request`` dict. Cookies, the client address and the values of the query string only
    with ``send_default_pii``. The URL is sent without userinfo and fragment."""
    data = {'url': filtered_url(url), 'method': method, 'query_string': filtered_query(query_string),
            'headers': headers(header_pairs), 'env': dict(env or {})}
    if monitorio.send_default_pii:
        if remote_addr:
            data['env']['REMOTE_ADDR'] = remote_addr
        if cookie_values is not None:
            data['cookies'] = scrubbed(dict(cookie_values))
        elif cookie_header:
            data['cookies'] = cookies(cookie_header)
    return data


def set_user(event, user, forwarded_for=None, remote_addr=None):
    """Add ``user`` (a dict, possibly empty) and the client IP, only with ``send_default_pii``.
    A user that is only an IP address, from an outer layer, gains the identity."""
    if not monitorio.send_default_pii:
        return
    current = event.get('user')
    if current:
        if user and isinstance(current, dict) and not any(current.get(field) for field in _IDENTITY_FIELDS):
            event['user'] = dict(current, **user)
        return
    user = dict(user or {})
    ip = client_ip(forwarded_for, remote_addr)
    if ip:
        user['ip_address'] = ip
    if user:
        event['user'] = user


_ID_SEGMENT = re.compile(
    r'^(?:\d+'
    r'|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
    r'|(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{16,}'
    r'|(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{20,})$')


def normalized_path(path):
    """``path`` with id-like segments (numbers, UUIDs, long hex, ULIDs, long mixed tokens) replaced by ``{id}``."""
    segments = (path or '/').split('/')
    return '/'.join('{id}' if _ID_SEGMENT.match(segment) else segment for segment in segments) or '/'
