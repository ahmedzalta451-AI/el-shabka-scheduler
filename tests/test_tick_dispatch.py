"""The tick check runs unwatched in a loop, so its decision is a pure function on a run list."""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.collect import tick_decision  # noqa: E402

NOW = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)


def run(minutes_ago, status="completed", conclusion="success"):
    return {"created_at": (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status, "conclusion": conclusion}


class TickDecision(unittest.TestCase):
    def test_recent_run_means_no_dispatch(self):
        action, reason = tick_decision([run(10)], now=NOW)
        self.assertEqual(action, "wait")
        self.assertIn("10 minutes old", reason)

    def test_stale_run_is_dispatched(self):
        action, _ = tick_decision([run(61)], now=NOW)
        self.assertEqual(action, "dispatch")

    def test_exactly_at_cadence_is_dispatched(self):
        action, _ = tick_decision([run(60)], now=NOW)
        self.assertEqual(action, "dispatch")

    def test_queued_run_counts_as_fresh(self):
        action, _ = tick_decision([run(3, status="queued", conclusion=None)], now=NOW)
        self.assertEqual(action, "wait")

    def test_no_runs_at_all_is_dispatched(self):
        action, reason = tick_decision([], now=NOW)
        self.assertEqual(action, "dispatch")
        self.assertIn("ever been recorded", reason)

    def test_unreadable_list_is_dispatched(self):
        action, reason = tick_decision(None, now=NOW)
        self.assertEqual(action, "dispatch")
        self.assertIn("could not be read", reason)

    def test_newest_of_several_wins(self):
        action, _ = tick_decision([run(200), run(5), run(90)], now=NOW)
        self.assertEqual(action, "wait")

    def test_unparseable_dates_are_ignored(self):
        action, reason = tick_decision([{"created_at": "not a date"}], now=NOW)
        self.assertEqual(action, "dispatch")
        self.assertIn("ever been recorded", reason)


if __name__ == "__main__":
    unittest.main()
