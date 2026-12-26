"""Tests never touch the network.

Discovery imports this module first (alphabetical order), and importing it
replaces the HTTP transport for the whole test run: any real request — to USC,
ntfy.sh, Rate My Professors, anywhere — raises instead of being sent. Tests
use fake clients and fake sessions; ``tests/live_alarm_check.py`` is the one
deliberate live check and is run by hand, not by discovery.
"""

from __future__ import annotations

import unittest

import requests
import requests.adapters


class NetworkRefused(RuntimeError):
    pass


def _refuse(self, request, **kwargs):
    raise NetworkRefused(
        f"Tests must not use the network (tried {request.method} "
        f"{request.url.split('?')[0]})"
    )


requests.adapters.HTTPAdapter.send = _refuse


class OfflineGuardTest(unittest.TestCase):
    def test_real_requests_are_refused(self):
        with self.assertRaises(NetworkRefused):
            requests.get("https://classes.usc.edu/api/Terms/Active", timeout=1)
