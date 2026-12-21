"""Where an alarm lands, with which credential, and what it is allowed to say there.

The commit token was re-scoped on 10 December: it kept Issues access on the public scheduler repo
but lost it on the private lab repo, so every alarm after that printed "could not be raised" and
reached nobody. These pin the replacement: alarms live in the scheduler repo, written with the
workflow's own token when there is one, and a caller can supply a body that carries no private data.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools import alerts  # noqa: E402


class Target(unittest.TestCase):
    def test_alarms_live_where_the_token_can_write(self):
        # flipping this back to the private repo needs a token that can comment and close there,
        # or the alarm is a dead end again
        self.assertEqual(alerts.ALARM_REPO, alerts.SCHED_REPO)

    def test_the_workflow_token_wins_for_issues(self):
        old = os.environ.get("ALARM_GH_TOKEN"), os.environ.get("GH_COMMIT_TOKEN")
        try:
            os.environ["GH_COMMIT_TOKEN"] = "commit-token"
            os.environ["ALARM_GH_TOKEN"] = "workflow-token"
            self.assertEqual(alerts._issue_token(), "workflow-token")
            del os.environ["ALARM_GH_TOKEN"]
            self.assertEqual(alerts._issue_token(), "commit-token")
        finally:
            for key, value in zip(("ALARM_GH_TOKEN", "GH_COMMIT_TOKEN"), old):
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


class Body(unittest.TestCase):
    def setUp(self):
        self.posted = []
        self._api = alerts.api
        self._open = alerts._open_issue
        alerts._open_issue = lambda title: None
        alerts.api = lambda path, method="GET", body=None, token=None: (
            self.posted.append((path, body, token)) or {"number": 7, "html_url": "https://example/7"})

    def tearDown(self):
        alerts.api = self._api
        alerts._open_issue = self._open

    def test_safe_lines_replace_the_detail(self):
        alerts.shout("store", "a store stopped being written",
                     ["- `sportmonks`: last run 30.0h old, internal detail"],
                     public_lines=["1 of 9 stores stopped: sportmonks (30h)"])
        path, body, _token = self.posted[-1]
        self.assertIn(alerts.ALARM_REPO, path)
        self.assertIn("sportmonks (30h)", body["body"])
        self.assertNotIn("internal detail", body["body"])

    def test_without_safe_lines_the_detail_is_kept(self):
        alerts.shout("unsettled", "1 fixture(s) finished with no result",
                     ["- 2026-12-13 | Egyptian League | Ahly vs Zamalek | 3.1h after kickoff"])
        _path, body, _token = self.posted[-1]
        self.assertIn("Ahly vs Zamalek", body["body"])

    def test_a_repeated_alarm_bumps_the_open_issue_instead_of_opening_another(self):
        alerts._open_issue = lambda title: {"number": 3, "html_url": "https://example/3"}
        self._last = alerts._last_comment_age
        alerts._last_comment_age = lambda issue: alerts.COMMENT_COOLDOWN + 60
        try:
            action, url = alerts.shout("store", "a store stopped being written", ["x"])
        finally:
            alerts._last_comment_age = self._last
        self.assertEqual(action, "bumped")
        self.assertIn("/issues/3/comments", self.posted[-1][0])


class Clearing(unittest.TestCase):
    def test_clear_looks_in_both_repos(self):
        seen = []
        old = alerts.api
        alerts.api = lambda path, method="GET", body=None, token=None: (seen.append(path) or [])
        try:
            alerts.clear_alarm("store", lambda title: True)
        finally:
            alerts.api = old
        self.assertTrue(any(alerts.ALARM_REPO in p for p in seen))
        self.assertTrue(any(alerts.LAB_REPO in p for p in seen))


class SelftestSweep(unittest.TestCase):
    """A selftest issue left open is closed by the collector; a real alarm never is."""

    def _run(self, issues):
        patched = []
        old = alerts.api

        def fake(path, method="GET", body=None, token=None):
            if method == "GET":
                return issues
            patched.append((path, body))
            return {}

        alerts.api = fake
        try:
            closed = alerts.close_leftover_selftests()
        finally:
            alerts.api = old
        return closed, patched

    def test_a_fabricated_selftest_issue_is_closed(self):
        closed, patched = self._run([{
            "number": 4, "title": "[alarm] selftest: collector heartbeat stopped",
            "body": "selftest: this is a fabricated heartbeat, the issue closes right after."}])
        self.assertEqual(closed, [4])
        self.assertEqual(patched[0][1]["state"], "closed")

    def test_a_real_alarm_is_never_swept(self):
        closed, patched = self._run([
            {"number": 5, "title": "[alarm] collector heartbeat stopped",
             "body": "- `results`: last heartbeat 2026-12-21T09:13:19Z, 90 minutes ago (limit 20)"},
            {"number": 6, "title": "[alarm] selftest: looks like a test but is not one",
             "body": "- a real failure that someone titled badly"},
        ])
        self.assertEqual(closed, [])
        self.assertEqual(patched, [])


if __name__ == "__main__":
    unittest.main()
