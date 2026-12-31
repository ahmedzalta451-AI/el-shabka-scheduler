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


class HeartbeatRidesTheCommit(unittest.TestCase):
    """The marker has to be written into the tree before the commit, stamped from the artefact.

    Written afterwards through the contents API it landed in a second commit and drifted from the
    file for good (31 December: file 15:30Z, heartbeat 30 December 15:56Z).
    """

    def setUp(self):
        import tempfile
        from tools import lab_run
        self.lab_run = lab_run
        self.tmp = tempfile.mkdtemp()
        self._work = lab_run.WORK_DIR
        lab_run.WORK_DIR = self.tmp

    def tearDown(self):
        self.lab_run.WORK_DIR = self._work

    def _job(self):
        return {"name": "fotmob", "heartbeat": ["lab_summary"],
                "heartbeat_at": ["data_private/team_summary.json", "generated_at"]}

    def test_the_marker_carries_the_artefact_stamp(self):
        import json, os
        os.makedirs(os.path.join(self.tmp, "data_private"), exist_ok=True)
        with open(os.path.join(self.tmp, "data_private", "team_summary.json"), "w", encoding="utf-8") as fh:
            json.dump({"generated_at": "2026-12-31T15:30:40Z"}, fh)
        written = self.lab_run.write_heartbeats(self._job(), "team_summary: 133 clubs", 0)
        self.assertEqual(written, ["lab_summary"])
        with open(os.path.join(self.tmp, "data_private", "heartbeat", "lab_summary.json"), encoding="utf-8") as fh:
            hb = json.load(fh)
        self.assertEqual(hb["last_run_utc"], "2026-12-31T15:30:40Z")
        self.assertEqual(hb["job"], "lab_summary")

    def test_a_missing_artefact_stamp_falls_back_to_the_clock(self):
        written = self.lab_run.write_heartbeats(self._job(), "", 0)
        self.assertEqual(written, ["lab_summary"])

    def test_a_job_without_a_heartbeat_writes_nothing(self):
        self.assertEqual(self.lab_run.write_heartbeats({"name": "copa"}, "", 0), [])
