"""Where an alarm lands, and what it is allowed to say there.

The commit token was re-scoped on 10 December and kept Issues access on the public scheduler repo
but lost it on the private lab repo, so every alarm since then printed "could not be raised" and
reached nobody. These pin the fallback: the private repo when it answers, the public repo with a
body that carries no private data when it does not.
"""
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools import alerts  # noqa: E402


def forbidden(*a, **k):
    raise urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", {}, None)


def allowed(*a, **k):
    return []


class ChannelChoice(unittest.TestCase):
    def setUp(self):
        alerts._target_cache.clear()

    def tearDown(self):
        alerts._target_cache.clear()

    def test_private_repo_is_used_when_it_answers(self):
        self.assertEqual(alerts._issues_target(probe=allowed), (alerts.LAB_REPO, False))

    def test_a_refused_private_repo_falls_back_to_the_public_one(self):
        self.assertEqual(alerts._issues_target(probe=forbidden), (alerts.SCHED_REPO, True))

    def test_clear_covers_both_places(self):
        alerts._issues_target(probe=forbidden)
        self.assertEqual(alerts._alarm_repos(), [alerts.SCHED_REPO, alerts.LAB_REPO])


class PublicBody(unittest.TestCase):
    """A public issue must never repeat what was written for the private one."""

    def setUp(self):
        alerts._target_cache.clear()
        alerts._target_cache.append((alerts.SCHED_REPO, True))
        self.posted = []
        self._api = alerts.api
        self._open = alerts._open_issue
        alerts._open_issue = lambda title: None
        alerts.api = lambda path, method="GET", body=None: (
            self.posted.append((path, body)) or {"number": 7, "html_url": "https://example/7"})

    def tearDown(self):
        alerts.api = self._api
        alerts._open_issue = self._open
        alerts._target_cache.clear()

    def test_public_body_uses_only_the_safe_lines(self):
        alerts.shout("store", "a store stopped being written",
                     ["- `sportmonks`: last run 30.0h old, secret-ish detail"],
                     public_lines=["1 of 9 stores stopped being written: sportmonks (30h)"])
        path, body = self.posted[-1]
        self.assertIn(alerts.SCHED_REPO, path)
        self.assertIn("sportmonks (30h)", body["body"])
        self.assertNotIn("secret-ish", body["body"])

    def test_public_body_without_safe_lines_names_nothing(self):
        alerts.shout("unsettled", "2 fixture(s) finished with no result",
                     ["- 2026-12-13 | Egyptian League | Ahly vs Zamalek | 3.1h after kickoff"])
        path, body = self.posted[-1]
        self.assertIn(alerts.SCHED_REPO, path)
        self.assertNotIn("Zamalek", body["body"])
        self.assertIn("run log", body["body"])


if __name__ == "__main__":
    unittest.main()
