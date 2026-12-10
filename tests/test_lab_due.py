"""The lab pass decides on its own whether an hour of collection is missing.

That decision runs unwatched inside a public loop, so it is a pure function of the store's own
last-run stamp: these pin the three answers it can give.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.lab_run import due_decision  # noqa: E402

NOW = datetime(2026, 12, 10, 12, 40, tzinfo=timezone.utc)


def stamp(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class DueDecision(unittest.TestCase):
    def test_fresh_run_is_left_alone(self):
        run, reason = due_decision(stamp(10), NOW, 60)
        self.assertFalse(run)
        self.assertIn("10 minutes old", reason)

    def test_stale_run_is_collected(self):
        run, reason = due_decision(stamp(430), NOW, 60)
        self.assertTrue(run)
        self.assertIn("430 minutes old", reason)

    def test_the_boundary_is_the_cadence(self):
        self.assertFalse(due_decision(stamp(59), NOW, 60)[0])
        self.assertTrue(due_decision(stamp(60), NOW, 60)[0])

    def test_missing_or_broken_stamp_counts_as_due(self):
        self.assertTrue(due_decision(None, NOW, 60)[0])
        self.assertTrue(due_decision("", NOW, 60)[0])
        self.assertTrue(due_decision("yesterday", NOW, 60)[0])


if __name__ == "__main__":
    unittest.main()
