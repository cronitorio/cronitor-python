"""Monitor.io's ingest hosts, and the walk from one to the next when a host does not answer.

``monitorio.ingest_url`` picks the hosts. One of Monitor.io's own hosts stands for its region: a ping or an
error event goes to the first host of that region, and to the next one when it gets no HTTP response.
Each host is tried once. Any other URL (a proxy, a test server) is the only host tried.
"""
import threading
import time

import requests

# in the order they are tried; a request for the EU never goes to a US host
US_HOSTS = ('https://ingest.monitor.io', 'https://cronitor.link', 'https://monitor.io')
EU_HOSTS = ('https://eu.ingest.monitor.io', 'https://eu.cronitor.link')

HOSTNAMES = frozenset(host.split('://')[1] for host in US_HOSTS + EU_HOSTS)

# the request got no HTTP response: DNS, connection or TLS failure, or a timeout
NO_RESPONSE = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)

REMEMBER_SECONDS = 5 * 60
# The fallback host that answered and when, by time.monotonic(). Pings and error events share it.
# It is one tuple that is replaced whole, so every thread reads a host with its own time.
_answered = (None, 0.0)
_walking = threading.local()


def one_attempt():
    """True while this thread sends a request that has several hosts: none of them is sent it twice."""
    return getattr(_walking, 'several_hosts', False)


def _hosts(base):
    """Every base URL that a request for ``base`` can be sent to, in order."""
    configured = base.lower()
    # https://monitor.io as the ingest URL is a host of its own
    if configured in US_HOSTS[:2]:
        return US_HOSTS
    if configured in EU_HOSTS:
        return EU_HOSTS
    return (base,)


def walk(base, send):
    """Call ``send(host)`` with each host for ``base`` in turn until one gives an HTTP response, and return it.

    ``base`` is ``monitorio.ingest_url`` with a scheme and no trailing slash. A response of any status
    ends the walk. When the last host gives no response either, its exception is raised.

    A host other than the first one that answers is remembered for REMEMBER_SECONDS: until then a walk
    tries it first and the other hosts after it. Another host that answers such a walk takes its place.
    """
    global _answered
    hosts = _hosts(base)
    first = hosts[0]
    answered, at = _answered
    if answered in hosts and time.monotonic() - at < REMEMBER_SECONDS:
        hosts = (answered,) + tuple(host for host in hosts if host != answered)
    _walking.several_hosts = len(hosts) > 1
    try:
        for host in hosts:
            try:
                response = send(host)
            except NO_RESPONSE:
                if host == hosts[-1]:
                    raise
                continue
            if host != hosts[0]:
                _answered = (None, 0.0) if host == first else (host, time.monotonic())
            return response
    finally:
        _walking.several_hosts = False
