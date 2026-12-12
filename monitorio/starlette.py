"""Starlette and FastAPI integration, installed by ``monitorio.init()`` when Starlette is
importable. Every application runs inside the ASGI middleware with the route path,
for example ``/orders/{order_id}``, as the transaction.
"""
import functools

from . import capture
from .asgi import MonitorioASGIMiddleware


def install():
    from starlette.applications import Starlette

    starlette_call = Starlette.__call__

    async def __call__(self, asgi_scope, receive, send):
        app = functools.partial(_call_app, starlette_call, self)
        middleware = MonitorioASGIMiddleware(app, mechanism='starlette', transaction=_route_path)
        return await middleware(asgi_scope, receive, send)
    Starlette.__call__ = __call__
    capture.hide_frames(__call__)


async def _call_app(starlette_call, app, asgi_scope, receive, send):
    return await starlette_call(app, asgi_scope, receive, send)


capture.hide_frames(_call_app)


def _route_path(asgi_scope, app_root_path=''):
    path = getattr(asgi_scope.get('route'), 'path', None)
    if path is None:
        return None
    mount_prefix = asgi_scope.get('root_path', '')
    if mount_prefix.startswith(app_root_path):
        mount_prefix = mount_prefix[len(app_root_path):]
    return mount_prefix + path
