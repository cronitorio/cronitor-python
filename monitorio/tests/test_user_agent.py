import re
import unittest

from monitorio._user_agent import USER_AGENT
from monitorio._version import __version__


class UserAgentTest(unittest.TestCase):
    def test_format(self):
        pattern = r'^monitorio-python/%s \(python/[^;)]+; [a-z]+/[^;)]+\)$' % re.escape(__version__)
        self.assertRegex(USER_AGENT, pattern)
