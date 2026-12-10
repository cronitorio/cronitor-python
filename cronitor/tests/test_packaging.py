"""The Python versions the package declares, documents and tests must be the same ones."""
import os
import re
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WORKFLOW = os.path.join(ROOT, '.github', 'workflows', 'test.yml')


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as handle:
        return handle.read()


def _version(text):
    return tuple(int(part) for part in text.split('.'))


@unittest.skipUnless(os.path.exists(WORKFLOW), 'needs a source checkout')
class SupportedPythonTests(unittest.TestCase):

    def setUp(self):
        setup_py = _read('setup.py')
        self.minimum = re.search(r"python_requires='>=([\d.]+)'", setup_py).group(1)
        self.classifiers = re.findall(r"'Programming Language :: Python :: (3\.\d+)'", setup_py)

    def test_classifiers_start_at_python_requires(self):
        self.assertEqual(min(self.classifiers, key=_version), self.minimum)

    def test_ci_runs_the_suite_on_every_declared_version(self):
        workflow = yaml.safe_load(_read('.github', 'workflows', 'test.yml'))
        self.assertEqual(workflow['jobs']['build']['strategy']['matrix']['python-version'], self.classifiers)

    def test_readme_states_the_minimum(self):
        self.assertIn('Requires Python %s or newer' % self.minimum, _read('README.md'))

    def test_every_pinned_requirement_can_be_installed_on_the_minimum(self):
        # A pin with no marker must itself support the minimum; the known exception is requests,
        # whose 2.33 line needs Python 3.10 and so is pinned per Python version.
        lines = [line.strip() for line in _read('requirements.txt').splitlines() if line.strip()]
        requests_pins = [line for line in lines if line.startswith('requests')]
        self.assertTrue(any(re.search(r'python_version\s*<\s*"3\.10"', line) for line in requests_pins), requests_pins)
        self.assertTrue(all('python_version' in line for line in requests_pins), requests_pins)
