"""The guard in conftest.py that keeps the default test run on this machine."""
import socket

import pytest

import conftest


def test_connecting_to_another_host_is_refused_and_recorded():
    # 192.0.2.1 is a documentation address (RFC 5737); the guard refuses before any packet is sent
    with pytest.raises(conftest.NonLoopbackConnection):
        socket.create_connection(('192.0.2.1', 9), timeout=0.1)
    with pytest.raises(conftest.NonLoopbackConnection):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(('192.0.2.1', 9))
    with pytest.raises(conftest.NonLoopbackConnection):
        socket.getaddrinfo('monitorio.invalid', 443)
    # taking the record here keeps the autouse fixture from failing this test, as it would any other
    assert conftest._unreported() == ["resolve '192.0.2.1'", "connect to '192.0.2.1'", "resolve 'monitorio.invalid'"]


def test_loopback_is_allowed():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(('127.0.0.1', 0))
        server.listen(1)
        socket.create_connection(server.getsockname(), timeout=2).close()
    finally:
        server.close()
