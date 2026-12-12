"""Keeps the default test run off the network.

pytest loads this file before ``monitorio`` is imported, so the socket guard is in place before
the SDK's import-time sync thread, or any test, can open a connection.

- Every test fails if it (or a thread it started) connects to, or resolves, a host that is
  not loopback.
- Tests marked ``live`` call the real Monitor.io API. They are skipped, with the reason shown
  in the summary, unless ``MONITORIO_TEST_API_KEY`` (or ``CRONITOR_TEST_API_KEY``) is set.
"""
import ipaddress
import os
import socket

import pytest

LIVE_API_KEY_VARIABLE = 'MONITORIO_TEST_API_KEY'
LEGACY_LIVE_API_KEY_VARIABLE = 'CRONITOR_TEST_API_KEY'
LIVE_SKIP_REASON = 'live Monitor.io API test: set %s to run it' % LIVE_API_KEY_VARIABLE

_violations = []
_reported = 0
_network_allowed = False
_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


class NonLoopbackConnection(RuntimeError):
    """Raised by the guard. Not an OSError, so no HTTP client retries it."""


def _is_loopback(host):
    if isinstance(host, bytes):
        host = host.decode('ascii', 'replace')
    if host in (None, '', 'localhost'):
        return True
    try:
        return ipaddress.ip_address(str(host).split('%')[0]).is_loopback
    except ValueError:
        return False


def _guard(action, host):
    if _network_allowed or _is_loopback(host):
        return
    _violations.append('%s %r' % (action, host))
    raise NonLoopbackConnection('%s %r: tests must not leave the machine (see conftest.py)' % (action, host))


def _address_host(address):
    # AF_INET and AF_INET6 addresses are tuples; an AF_UNIX path never leaves the machine
    return address[0] if isinstance(address, tuple) and address else None


def guarded_connect(self, address):
    _guard('connect to', _address_host(address))
    return _connect(self, address)


def guarded_connect_ex(self, address):
    _guard('connect to', _address_host(address))
    return _connect_ex(self, address)


def guarded_getaddrinfo(host, *args, **kwargs):
    _guard('resolve', host)
    return _getaddrinfo(host, *args, **kwargs)


socket.socket.connect = guarded_connect
socket.socket.connect_ex = guarded_connect_ex
socket.getaddrinfo = guarded_getaddrinfo

# requests to the local test servers must not be handed to a proxy from the environment
for _name in ('NO_PROXY', 'no_proxy'):
    os.environ[_name] = ','.join(filter(None, [os.environ.get(_name), '127.0.0.1', 'localhost']))


def _live_enabled():
    return bool(os.getenv(LIVE_API_KEY_VARIABLE) or os.getenv(LEGACY_LIVE_API_KEY_VARIABLE))


def pytest_report_header(config):
    live = 'enabled' if _live_enabled() else 'skipped (set %s to run them)' % LIVE_API_KEY_VARIABLE
    return ['network: only loopback connections are allowed outside live tests',
            'live Monitor.io API tests: %s' % live]


def pytest_collection_modifyitems(config, items):
    if _live_enabled():
        return
    for item in items:
        if item.get_closest_marker('live') is not None:
            item.add_marker(pytest.mark.skip(reason=LIVE_SKIP_REASON))


def _unreported():
    global _reported
    new = _violations[_reported:]
    _reported = len(_violations)
    return new


@pytest.fixture(autouse=True)
def no_network(request):
    """Fails the test when something tried to reach a host that is not loopback."""
    global _network_allowed
    _network_allowed = request.node.get_closest_marker('live') is not None and _live_enabled()
    try:
        yield
    finally:
        _network_allowed = False
    attempts = _unreported()
    if attempts:
        pytest.fail('network access during this test: %s' % '; '.join(attempts), pytrace=False)


def pytest_sessionfinish(session, exitstatus):
    # a background thread can try after the last test has finished
    attempts = _unreported()
    if attempts:
        print('\nnetwork access outside a test: %s' % '; '.join(attempts))
        session.exitstatus = 1
