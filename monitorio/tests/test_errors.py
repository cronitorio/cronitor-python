import json
import unittest
from unittest.mock import Mock, patch

import monitorio

FAKE_API_KEY = 'rest-api-key-123'

APP_DATA = {
    'key': 'app_0123456789abcdef',
    'name': 'Billing API',
    'ingest_key': 'ing_abc123', 'ingest_url': 'https://monitorio.link',
    'created': '2026-10-01T00:00:00Z',
    'updated': '2026-10-01T00:00:00Z',
}

GROUP_DATA = {
    'key': 'err_0123456789abcdef',
    'title': 'ValueError: bad input',
    'level': 'error',
    'status': 'open',
    'count': 12,
}


def _mock_response(status_code=200, json_data=None, text=''):
    resp = Mock()
    resp.status_code = status_code
    resp.text = text
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class ErrorAppTests(unittest.TestCase):

    def setUp(self):
        self._saved_key = monitorio.api_key
        monitorio.api_key = FAKE_API_KEY

    def tearDown(self):
        monitorio.api_key = self._saved_key

    @patch('monitorio.ErrorApp._req.post')
    def test_create(self, mock_post):
        mock_post.return_value = _mock_response(201, APP_DATA)
        app = monitorio.ErrorApp.create(name='Billing API')
        self.assertEqual(app.key, APP_DATA['key'])
        self.assertEqual(app.name, 'Billing API')
        self.assertEqual(app.ingest_key, APP_DATA['ingest_key'])
        self.assertEqual(app.data.ingest_url, APP_DATA['ingest_url'])
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], 'https://monitor.io/api/error-apps')
        self.assertEqual(kwargs['auth'], (FAKE_API_KEY, ''))
        self.assertEqual(json.loads(kwargs['data']), {'name': 'Billing API'})

    @patch('monitorio.ErrorApp._req.get')
    def test_list_and_auto_paginate(self, mock_get):
        app2 = dict(APP_DATA, key='app_fedcba9876543210', name='Worker')
        mock_get.side_effect = [
            _mock_response(200, {'error_apps': [APP_DATA]}),
            _mock_response(200, {'error_apps': [app2]}),
            _mock_response(200, {'error_apps': []}),
        ]
        apps = monitorio.ErrorApp.list(pageSize=1, auto_paginate=True)
        self.assertEqual([a.key for a in apps], [APP_DATA['key'], app2['key']])
        self.assertEqual(mock_get.call_count, 3)
        self.assertEqual(mock_get.call_args_list[0][1]['params'], {'page': 1, 'pageSize': 1})
        self.assertEqual(mock_get.call_args_list[1][1]['params'], {'page': 2, 'pageSize': 1})

    @patch('monitorio.ErrorApp._req.get')
    def test_get_data_and_not_found(self, mock_get):
        mock_get.return_value = _mock_response(200, APP_DATA)
        app = monitorio.ErrorApp(APP_DATA['key'])
        self.assertEqual(app.data.name, 'Billing API')
        self.assertEqual(app.ingest_key, APP_DATA['ingest_key'])
        self.assertEqual(mock_get.call_args[0][0], 'https://monitor.io/api/error-apps/' + APP_DATA['key'])

        mock_get.return_value = _mock_response(404, text='Not found')
        with self.assertRaises(monitorio.ErrorAppNotFound):
            monitorio.ErrorApp('app_missing').data

    @patch('monitorio.ErrorApp._req.patch')
    def test_update(self, mock_patch):
        updated = dict(APP_DATA, name='Payments API')
        mock_patch.return_value = _mock_response(200, updated)
        app = monitorio.ErrorApp(APP_DATA['key'])
        result = app.update(name='Payments API', api_key='override-key')
        self.assertIs(result, app)
        self.assertEqual(app.name, 'Payments API')
        args, kwargs = mock_patch.call_args
        self.assertEqual(args[0], 'https://monitor.io/api/error-apps/' + APP_DATA['key'])
        self.assertEqual(kwargs['auth'], ('override-key', ''))
        self.assertEqual(json.loads(kwargs['data']), {'name': 'Payments API'})

    @patch('monitorio.ErrorApp._req.delete')
    def test_delete(self, mock_delete):
        mock_delete.return_value = _mock_response(204)
        self.assertTrue(monitorio.ErrorApp(APP_DATA['key']).delete())
        self.assertEqual(mock_delete.call_args[0][0], 'https://monitor.io/api/error-apps/' + APP_DATA['key'])

    @patch('monitorio.ErrorApp._req.post')
    def test_rotate_key_refreshes_ingest_key_and_returns_instance(self, mock_post):
        rotated = dict(APP_DATA, ingest_key='ing_new999')
        mock_post.return_value = _mock_response(200, rotated)
        app = monitorio.ErrorApp(APP_DATA['key'])
        app.data = APP_DATA
        result = app.rotate_key()
        self.assertIs(result, app)
        self.assertEqual(app.ingest_key, 'ing_new999')
        self.assertEqual(app.data.ingest_key, 'ing_new999')
        self.assertEqual(mock_post.call_args[0][0], 'https://monitor.io/api/error-apps/%s/rotate-key' % APP_DATA['key'])

    def test_missing_api_key_raises_authentication_error(self):
        monitorio.api_key = None
        with self.assertRaises(monitorio.AuthenticationError):
            monitorio.ErrorApp.create(name='No Key')

    @patch('monitorio.ErrorApp._req.post')
    def test_validation_and_auth_errors(self, mock_post):
        mock_post.return_value = _mock_response(400, text='name required')
        with self.assertRaises(monitorio.APIValidationError):
            monitorio.ErrorApp.create(name='')

        mock_post.return_value = _mock_response(401, text='unauthorized')
        with self.assertRaises(monitorio.AuthenticationError):
            monitorio.ErrorApp.create(name='Billing')


class ErrorGroupTests(unittest.TestCase):

    def setUp(self):
        self._saved_key = monitorio.api_key
        monitorio.api_key = FAKE_API_KEY

    def tearDown(self):
        monitorio.api_key = self._saved_key

    @patch('monitorio.ErrorGroup._req.get')
    def test_list_with_filters(self, mock_get):
        mock_get.return_value = _mock_response(200, {'errors': [GROUP_DATA]})
        groups = monitorio.ErrorGroup.list(
            app='app_0123456789abcdef',
            env='production',
            status='open',
            level='error',
            q='ValueError',
            orderBy='last_seen',
            page=2,
            pageSize=25,
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].key, GROUP_DATA['key'])
        self.assertEqual(groups[0].data.title, GROUP_DATA['title'])
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], 'https://monitor.io/api/errors')
        self.assertEqual(kwargs['params'], {
            'app': 'app_0123456789abcdef',
            'env': 'production',
            'status': 'open',
            'level': 'error',
            'q': 'ValueError',
            'orderBy': 'last_seen',
            'page': 2,
            'pageSize': 25,
        })

    @patch('monitorio.ErrorGroup._req.get')
    def test_get_data_and_not_found(self, mock_get):
        mock_get.return_value = _mock_response(200, GROUP_DATA)
        group = monitorio.ErrorGroup(GROUP_DATA['key'])
        self.assertEqual(group.data.status, 'open')
        self.assertEqual(mock_get.call_args[0][0], 'https://monitor.io/api/errors/' + GROUP_DATA['key'])

        mock_get.return_value = _mock_response(404, text='Not found')
        with self.assertRaises(monitorio.ErrorGroupNotFound):
            monitorio.ErrorGroup('err_missing').data

    @patch('monitorio.ErrorGroup._req.patch')
    def test_update_status(self, mock_patch):
        resolved = dict(GROUP_DATA, status='resolved')
        mock_patch.return_value = _mock_response(200, resolved)
        group = monitorio.ErrorGroup(GROUP_DATA['key'])
        result = group.update(status='resolved', env='production')
        self.assertIs(result, group)
        self.assertEqual(group.data.status, 'resolved')
        args, kwargs = mock_patch.call_args
        self.assertEqual(args[0], 'https://monitor.io/api/errors/' + GROUP_DATA['key'])
        self.assertEqual(json.loads(kwargs['data']), {'status': 'resolved', 'env': 'production'})

    @patch('monitorio.ErrorGroup._req.get')
    def test_events_and_single_event(self, mock_get):
        events_payload = {'data': [{'event_id': 'e1'}], 'next_cursor': 'cur2', 'has_more': True}
        mock_get.return_value = _mock_response(200, events_payload)
        group = monitorio.ErrorGroup(GROUP_DATA['key'])
        res = group.events(env='production', app='app_1', cursor='cur1', limit=20)
        self.assertEqual(res, events_payload)
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], 'https://monitor.io/api/errors/%s/events' % GROUP_DATA['key'])
        self.assertEqual(kwargs['params'], {'env': 'production', 'app': 'app_1', 'cursor': 'cur1', 'limit': 20})

        event_payload = {'event_id': 'e1', 'level': 'error', 'tags': {'cronitor.monitor': 'nightly'}}
        mock_get.return_value = _mock_response(200, event_payload)
        event = group.event('e1')
        self.assertEqual(event, event_payload)
        self.assertEqual(mock_get.call_args[0][0], 'https://monitor.io/api/errors/%s/events/e1' % GROUP_DATA['key'])


class AutoPaginateTests(unittest.TestCase):

    def setUp(self):
        self._saved_key = monitorio.api_key
        monitorio.api_key = FAKE_API_KEY

    def tearDown(self):
        monitorio.api_key = self._saved_key

    def test_page_size_above_the_api_maximum_still_returns_every_row(self):
        rows = [{'key': 'row_%d' % n} for n in range(450)]

        for resource, list_key in ((monitorio.ErrorApp, 'error_apps'), (monitorio.ErrorGroup, 'errors')):
            def get(url, params=None, list_key=list_key, **kwargs):
                size = min(params['pageSize'], 200)
                start = (params['page'] - 1) * size
                return _mock_response(200, {list_key: rows[start:start + size]})

            with patch.object(resource._req, 'get', side_effect=get):
                found = resource.list(pageSize=500, auto_paginate=True)
            self.assertEqual([item.key for item in found], [row['key'] for row in rows], resource.__name__)
