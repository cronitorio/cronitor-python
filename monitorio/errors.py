import json

import monitorio
from ._user_agent import USER_AGENT
from .monitor import Struct, retry_session

API_BASE_URL = 'https://monitor.io'
# the API returns at most this many rows in a page, whatever pageSize asks for
MAX_PAGE_SIZE = 200


def _require_api_key(api_key):
    key = api_key or monitorio.api_key
    if not key:
        raise monitorio.AuthenticationError('No api_key detected. Set monitorio.api_key or pass api_key.')
    return key


def _headers(api_version=None, json_body=False):
    headers = {'User-Agent': USER_AGENT}
    if json_body:
        headers['Content-Type'] = 'application/json'
    version = api_version or monitorio.api_version
    if version:
        headers['Cronitor-Version'] = version
    return headers


def _raise_for_error(resp, not_found_exc=None, not_found_msg=None):
    if 200 <= resp.status_code < 300:
        return
    if resp.status_code in (401, 403):
        raise monitorio.AuthenticationError(resp.text)
    if resp.status_code in (400, 422):
        raise monitorio.APIValidationError(resp.text)
    if resp.status_code == 404 and not_found_exc is not None:
        raise not_found_exc(not_found_msg)
    raise monitorio.APIError('Unexpected error (%s): %s' % (resp.status_code, resp.text))


def _extract_list(body, keys):
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in keys:
            if key in body:
                return body[key]
    return []


class ErrorApp(object):
    _req = retry_session(retries=3)

    @classmethod
    def _api_url(cls, key=None):
        if not key:
            return '{}/api/error-apps'.format(API_BASE_URL)
        return '{}/api/error-apps/{}'.format(API_BASE_URL, key)

    @classmethod
    def create(cls, name, api_key=None, **kwargs):
        key = _require_api_key(api_key)
        timeout = monitorio.timeout or 10
        payload = dict(kwargs, name=name)
        resp = cls._req.post(
            cls._api_url(),
            auth=(key, ''),
            data=json.dumps(payload),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp)
        data = resp.json()
        app = cls(data['key'], api_key=api_key)
        app.data = data
        return app

    @classmethod
    def list(cls, page=1, pageSize=50, auto_paginate=False, api_key=None):
        if auto_paginate:
            pageSize = min(pageSize, MAX_PAGE_SIZE)
        apps = []
        current_page = page
        while True:
            result = cls._fetch_page(current_page, pageSize, api_key=api_key)
            apps.extend(result)
            if not auto_paginate or len(result) < pageSize:
                break
            current_page += 1
        return apps

    @classmethod
    def _fetch_page(cls, page, pageSize, api_key=None):
        key = _require_api_key(api_key)
        timeout = monitorio.timeout or 10
        resp = cls._req.get(
            cls._api_url(),
            auth=(key, ''),
            params={'page': page, 'pageSize': pageSize},
            headers=_headers(),
            timeout=timeout,
        )
        _raise_for_error(resp)
        items = _extract_list(resp.json(), ('error_apps', 'apps', 'data'))
        apps = []
        for item in items:
            app = cls(item['key'], api_key=api_key)
            app.data = item
            apps.append(app)
        return apps

    def __init__(self, key, api_key=None):
        self.key = key
        self.api_key = api_key or monitorio.api_key
        self._data = None

    @property
    def data(self):
        if self._data and type(self._data) is not Struct:
            self._data = Struct(**self._data)
        elif not self._data:
            self._data = Struct(**self._fetch())
        return self._data

    @data.setter
    def data(self, data):
        self._data = Struct(**data)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self.data, name)

    def _fetch(self, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        resp = self._req.get(
            self._api_url(self.key),
            auth=(key, ''),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorAppNotFound, "ErrorApp '%s' not found" % self.key)
        return resp.json()

    def update(self, name=None, api_key=None, **kwargs):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        payload = dict(kwargs)
        if name is not None:
            payload['name'] = name
        resp = self._req.patch(
            self._api_url(self.key),
            auth=(key, ''),
            data=json.dumps(payload),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorAppNotFound, "ErrorApp '%s' not found" % self.key)
        self.data = resp.json()
        return self

    def delete(self, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        resp = self._req.delete(
            self._api_url(self.key),
            auth=(key, ''),
            headers=_headers(),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorAppNotFound, "ErrorApp '%s' not found" % self.key)
        return True

    def rotate_key(self, api_key=None):
        """Rotate the app's ingest key, refresh this instance, and return ``self``."""
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        resp = self._req.post(
            '{}/rotate-key'.format(self._api_url(self.key)),
            auth=(key, ''),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorAppNotFound, "ErrorApp '%s' not found" % self.key)
        self.data = resp.json()
        return self


class ErrorGroup(object):
    _req = retry_session(retries=3)

    @classmethod
    def _api_url(cls, key=None):
        if not key:
            return '{}/api/errors'.format(API_BASE_URL)
        return '{}/api/errors/{}'.format(API_BASE_URL, key)

    @classmethod
    def list(cls, app=None, env=None, status=None, level=None, start=None, end=None,
             q=None, orderBy=None, page=1, pageSize=50, auto_paginate=False, api_key=None):
        filters = {}
        for name, value in (
            ('app', app), ('env', env), ('status', status), ('level', level),
            ('start', start), ('end', end), ('q', q), ('orderBy', orderBy),
        ):
            if value is not None:
                filters[name] = value

        if auto_paginate:
            pageSize = min(pageSize, MAX_PAGE_SIZE)
        groups = []
        current_page = page
        while True:
            result = cls._fetch_page(current_page, pageSize, api_key=api_key, **filters)
            groups.extend(result)
            if not auto_paginate or len(result) < pageSize:
                break
            current_page += 1
        return groups

    @classmethod
    def _fetch_page(cls, page, pageSize, api_key=None, **filters):
        key = _require_api_key(api_key)
        timeout = monitorio.timeout or 10
        params = dict(filters, page=page, pageSize=pageSize)
        resp = cls._req.get(
            cls._api_url(),
            auth=(key, ''),
            params=params,
            headers=_headers(),
            timeout=timeout,
        )
        _raise_for_error(resp)
        items = _extract_list(resp.json(), ('errors', 'data', 'groups'))
        groups = []
        for item in items:
            group = cls(item['key'], api_key=api_key)
            group.data = item
            groups.append(group)
        return groups

    def __init__(self, key, api_key=None):
        self.key = key
        self.api_key = api_key or monitorio.api_key
        self._data = None

    @property
    def data(self):
        if self._data and type(self._data) is not Struct:
            self._data = Struct(**self._data)
        elif not self._data:
            self._data = Struct(**self._fetch())
        return self._data

    @data.setter
    def data(self, data):
        self._data = Struct(**data)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return getattr(self.data, name)

    def _fetch(self, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        resp = self._req.get(
            self._api_url(self.key),
            auth=(key, ''),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorGroupNotFound, "ErrorGroup '%s' not found" % self.key)
        return resp.json()

    def update(self, status, env=None, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        payload = {'status': status}
        if env is not None:
            payload['env'] = env
        resp = self._req.patch(
            self._api_url(self.key),
            auth=(key, ''),
            data=json.dumps(payload),
            headers=_headers(json_body=True),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorGroupNotFound, "ErrorGroup '%s' not found" % self.key)
        self.data = resp.json()
        return self

    def events(self, env=None, app=None, cursor=None, limit=50, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        params = {'limit': limit}
        for name, value in (('env', env), ('app', app), ('cursor', cursor)):
            if value is not None:
                params[name] = value
        resp = self._req.get(
            '{}/events'.format(self._api_url(self.key)),
            auth=(key, ''),
            params=params,
            headers=_headers(),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorGroupNotFound, "ErrorGroup '%s' not found" % self.key)
        return resp.json()

    def event(self, event_id, api_key=None):
        key = _require_api_key(api_key or self.api_key)
        timeout = monitorio.timeout or 10
        resp = self._req.get(
            '{}/events/{}'.format(self._api_url(self.key), event_id),
            auth=(key, ''),
            headers=_headers(),
            timeout=timeout,
        )
        _raise_for_error(resp, monitorio.ErrorGroupNotFound, "Error event '%s' not found" % event_id)
        return resp.json()
