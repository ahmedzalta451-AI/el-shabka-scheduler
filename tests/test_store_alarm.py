"""The store alarm has to reach a person, not only a log line.

store_health.py in the private repo judged the stores, but its workflow cannot start any more, so
the judgement moved into the public loop. What is pinned here is the part that was missing there:
a stale store opens one alarm issue through the loop's own alarm path, a recovery closes it, and a
dry run stays quiet.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools import store_alarm  # noqa: E402

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def stamp(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class StoreAlarmNotifies(unittest.TestCase):
    def setUp(self):
        self.shouts = []
        self.clears = []
        self.written = []
        self._shout = store_alarm.alerts.shout
        self._clear = store_alarm.alerts.clear_alarm
        self._read_file = store_alarm.lab_run.read_file
        store_alarm.alerts.shout = lambda kind, title, lines, force=False, public_lines=None: (
            self.shouts.append((kind, title, lines, public_lines)) or ("opened", "url"))
        store_alarm.alerts.clear_alarm = lambda kind, match: (self.clears.append(kind) or [])
        store_alarm.lab_run.read_file = lambda path: None

    def tearDown(self):
        store_alarm.alerts.shout = self._shout
        store_alarm.alerts.clear_alarm = self._clear
        store_alarm.lab_run.read_file = self._read_file

    def _write(self, path, text, message):
        self.written.append((path, text, message))

    def test_a_stale_store_shouts_with_its_name(self):
        code = store_alarm.check(now=NOW, read=lambda spec: stamp(0.1), write=self._write,
                                 simulate={"365scores": 40}, notify=True)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.shouts), 1)
        kind, title, lines, public = self.shouts[0]
        self.assertEqual(kind, "store")
        # the title carries no count: it is the dedupe key, so it must not change per firing
        self.assertNotIn("365scores", title)
        self.assertNotIn("1 ", title)
        self.assertTrue(any("365scores" in line and "40.0h old" in line for line in lines),
                        "the stale store and its age have to be in the alarm body")
        self.assertEqual(self.clears, [])
        # the public-repo body keeps the store name and drops the note
        self.assertTrue(public and "365scores" in public[0])

    def test_every_store_ok_closes_the_issue_and_stays_quiet(self):
        code = store_alarm.check(now=NOW, read=lambda spec: stamp(0.1), write=self._write, notify=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.shouts, [])
        self.assertEqual(self.clears, ["store"])

    def test_a_dry_run_neither_writes_nor_shouts(self):
        code = store_alarm.check(now=NOW, read=lambda spec: stamp(0.1), write=self._write,
                                 simulate={"sportmonks": 30}, dry_run=True, notify=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.shouts, [])
        self.assertEqual(self.clears, [])
        self.assertEqual(self.written, [])

    def test_a_broken_alarm_path_does_not_raise(self):
        def boom(*a, **k):
            raise RuntimeError("issues API said no")
        store_alarm.alerts.shout = boom
        code = store_alarm.check(now=NOW, read=lambda spec: stamp(0.1), write=self._write,
                                 simulate={"fotmob": 30}, notify=True)
        self.assertEqual(code, 1, "a failed alarm must not change the verdict")


if __name__ == "__main__":
    unittest.main()
