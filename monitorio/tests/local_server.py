"""A recording HTTP server on 127.0.0.1, so tests that need a real socket never need a real host."""
import os
import threading
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

Received = namedtuple('Received', ['method', 'path', 'headers', 'body'])


class LocalServer(object):
    """``with LocalServer() as server:`` answers every request with ``status`` and keeps it in ``requests``."""

    def __init__(self, status=200, body=b'{}'):
        self.status = status
        self.body = body
        self.requests = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def _answer(self):
                length = int(self.headers.get('Content-Length') or 0)
                recorder.requests.append(Received(self.command, self.path, dict(self.headers.items()),
                                                  self.rfile.read(length)))
                self.send_response(recorder.status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(recorder.body)))
                self.end_headers()
                self.wfile.write(recorder.body)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._server.daemon_threads = True
        self.url = 'http://127.0.0.1:%d' % self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, name='local-test-server', daemon=True)

    def __enter__(self):
        # a proxy from the environment must not get the requests meant for this server
        no_proxy = ','.join(filter(None, [os.environ.get('NO_PROXY') or os.environ.get('no_proxy'), '127.0.0.1']))
        self._env = patch.dict(os.environ, {'NO_PROXY': no_proxy, 'no_proxy': no_proxy})
        self._env.start()
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._env.stop()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(5)
