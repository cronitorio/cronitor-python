import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

import monitorio

FAKE_API_KEY = 'cb54ac4fd16142469f2d84fc1bbebd84XXXDEADXXX'
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
YAML_PATH = os.path.join(ROOT, 'monitorio', 'tests', 'monitorio.yaml')

monitorio.api_key = FAKE_API_KEY
monitorio.timeout = 10

with open(YAML_PATH, 'r') as conf:
    YAML_DATA = yaml.safe_load(conf)


class MonitorioConfigTests(unittest.TestCase):

    def setUp(self):
        self._saved_config = monitorio.config

    def tearDown(self):
        monitorio.config = self._saved_config

    def test_read_config(self):
        data = monitorio.read_config(YAML_PATH, output=True)
        self.assertIn('jobs', data)
        self.assertIn('checks', data)
        self.assertIn('heartbeats', data)

    @patch('monitorio.Monitor.put', return_value=YAML_DATA)
    def test_validate_config(self, mock):
        monitorio.config = YAML_PATH
        monitorio.validate_config()
        mock.assert_called_once_with(monitors=YAML_DATA, rollback=True, format='yaml')

    @patch('monitorio.Monitor.put')
    def test_apply_config(self, mock):
        monitorio.config = YAML_PATH
        monitorio.apply_config()
        mock.assert_called_once_with(monitors=YAML_DATA, rollback=False, format='yaml')

    def test_apply_config_counts_errors_monitors(self):
        returned = dict(YAML_DATA, errors={'billing-errors': {'assertions': ['error.new = 0']}})
        monitorio.config = YAML_PATH
        with patch('monitorio.Monitor.put', return_value=returned):
            with self.assertLogs('monitorio', 'INFO') as logs:
                self.assertTrue(monitorio.apply_config())
        self.assertIn('6 monitors synced.', '\n'.join(logs.output))

    def test_monitorio_yaml_takes_precedence_over_cronitor_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, 'monitorio.yaml'), 'w') as fh:
                yaml.safe_dump({'jobs': {'from-monitorio': {'schedule': '* * * * *'}}}, fh)
            with open(os.path.join(directory, 'cronitor.yaml'), 'w') as fh:
                yaml.safe_dump({'jobs': {'from-cronitor': {'schedule': '* * * * *'}}}, fh)

            cwd = os.getcwd()
            os.chdir(directory)
            try:
                monitorio.config = None
                data = monitorio.read_config(output=True)
                self.assertEqual(monitorio.config, './monitorio.yaml')
                self.assertIn('from-monitorio', data['jobs'])
                self.assertNotIn('from-cronitor', data['jobs'])
            finally:
                os.chdir(cwd)

    def test_cronitor_yaml_fallback_when_monitorio_yaml_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, 'cronitor.yaml'), 'w') as fh:
                yaml.safe_dump({'jobs': {'from-cronitor': {'schedule': '* * * * *'}}}, fh)

            cwd = os.getcwd()
            os.chdir(directory)
            try:
                monitorio.config = None
                data = monitorio.read_config(output=True)
                self.assertEqual(monitorio.config, './cronitor.yaml')
                self.assertIn('from-cronitor', data['jobs'])

                monitorio.config = None
                with patch('monitorio.Monitor.put', return_value=data) as mock_put:
                    self.assertTrue(monitorio.apply_config())
                self.assertEqual(monitorio.config, './cronitor.yaml')
                mock_put.assert_called_once_with(monitors=data, rollback=False, format='yaml')
            finally:
                os.chdir(cwd)

    def test_missing_default_yaml_raises_config_validation_error(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                monitorio.config = None
                with self.assertRaises(monitorio.ConfigValidationError):
                    monitorio.read_config()
                with self.assertRaises(monitorio.ConfigValidationError):
                    monitorio.apply_config()
            finally:
                os.chdir(cwd)

    def test_generate_config_defaults_to_monitorio_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = os.getcwd()
            os.chdir(directory)
            try:
                monitorio.config = None
                with patch('monitorio.Monitor.as_yaml', return_value='jobs: {}\n'):
                    monitorio.generate_config()
                with open(os.path.join(directory, 'monitorio.yaml'), 'r') as fh:
                    self.assertEqual(fh.read(), 'jobs: {}\n')
            finally:
                os.chdir(cwd)


class EnvVarConfigTests(unittest.TestCase):
    """MONITORIO_* environment variables take precedence over CRONITOR_* fallbacks."""

    INSPECT_SCRIPT = (
        'import json, monitorio\n'
        'print(json.dumps({'
        '"api_key": monitorio.api_key, '
        '"api_version": monitorio.api_version, '
        '"environment": monitorio.environment, '
        '"config": monitorio.config, '
        '"timeout": monitorio.timeout, '
        '"ingest_key": monitorio.ingest_key, '
        '"ingest_url": monitorio.ingest_url, '
        '"ingest_timeout": monitorio.ingest_timeout, '
        '"release": monitorio.release'
        '}))\n'
    )

    def _run_inspect(self, extra_env):
        env = {k: v for k, v in os.environ.items() if not k.startswith(('CRONITOR_', 'MONITORIO_'))}
        env['PYTHONPATH'] = ROOT
        env.update(extra_env)
        result = subprocess.run([sys.executable, '-c', self.INSPECT_SCRIPT], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_monitorio_env_vars_take_precedence_over_cronitor_env_vars(self):
        with tempfile.TemporaryDirectory() as directory:
            mon_yaml = os.path.join(directory, 'm.yaml')
            cro_yaml = os.path.join(directory, 'c.yaml')
            for path in (mon_yaml, cro_yaml):
                with open(path, 'w') as fh:
                    fh.write('jobs: {}\n')

            values = self._run_inspect({
                'MONITORIO_API_KEY': 'mon-api-key',
                'CRONITOR_API_KEY': 'cro-api-key',
                'MONITORIO_API_VERSION': '2026-01-01',
                'CRONITOR_API_VERSION': '2020-10-01',
                'MONITORIO_ENVIRONMENT': 'mon-prod',
                'CRONITOR_ENVIRONMENT': 'cro-prod',
                'MONITORIO_CONFIG': mon_yaml,
                'CRONITOR_CONFIG': cro_yaml,
                'MONITORIO_TIMEOUT': '25',
                'CRONITOR_TIMEOUT': '15',
                'MONITORIO_INGEST_KEY': 'mon-ingest-key',
                'CRONITOR_INGEST_KEY': 'cro-ingest-key',
                'MONITORIO_INGEST_URL': 'https://eu.ingest.monitor.io',
                'CRONITOR_INGEST_URL': 'https://cronitor.link',
                'MONITORIO_INGEST_TIMEOUT': '8.5',
                'CRONITOR_INGEST_TIMEOUT': '3.5',
                'MONITORIO_RELEASE': '1.0.0',
                'CRONITOR_RELEASE': '0.9.0',
            })
            self.assertEqual(values, {
                'api_key': 'mon-api-key',
                'api_version': '2026-01-01',
                'environment': 'mon-prod',
                'config': mon_yaml,
                'timeout': 25,
                'ingest_key': 'mon-ingest-key',
                'ingest_url': 'https://eu.ingest.monitor.io',
                'ingest_timeout': 8.5,
                'release': '1.0.0',
            })

    def test_cronitor_env_vars_work_as_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            cro_yaml = os.path.join(directory, 'c.yaml')
            with open(cro_yaml, 'w') as fh:
                fh.write('jobs: {}\n')

            values = self._run_inspect({
                'CRONITOR_API_KEY': 'cro-api-key',
                'CRONITOR_API_VERSION': '2020-10-01',
                'CRONITOR_ENVIRONMENT': 'cro-staging',
                'CRONITOR_CONFIG': cro_yaml,
                'CRONITOR_TIMEOUT': '15',
                'CRONITOR_INGEST_KEY': 'cro-ingest-key',
                'CRONITOR_INGEST_URL': 'https://eu.cronitor.link',
                'CRONITOR_INGEST_TIMEOUT': '3.5',
                'CRONITOR_RELEASE': '0.9.0',
            })
            self.assertEqual(values, {
                'api_key': 'cro-api-key',
                'api_version': '2020-10-01',
                'environment': 'cro-staging',
                'config': cro_yaml,
                'timeout': 15,
                'ingest_key': 'cro-ingest-key',
                'ingest_url': 'https://eu.cronitor.link',
                'ingest_timeout': 3.5,
                'release': '0.9.0',
            })
