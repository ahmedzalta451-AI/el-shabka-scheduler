"""The store alarm has to reach a person, not only a log line.

store_health.py in the private repo judged the stores, but its workflow cannot start any more, so
the judgement moved into the public loop. What is pinned here is the part that was missing there:
a stale store opens one alarm issue through the loop's own alarm path, a recovery closes it, and a
dry run stays quiet.
"""
import json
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


class StoreAlarmFreshness(unittest.TestCase):
    """A store can keep a fresh run stamp while the data behind it stops growing.

    On 18 December every store was "ok" and the feature table's own run stamp was minutes old, yet
    its newest match was the 17th because football-data.co.uk had not rewritten its five league
    files since the 14th. Freshness is judged on dates, and it raises its own alarm.
    """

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

    def _read(self, newest):
        """Store specs are [path, key] pairs and get a fresh stamp; the meta file gets the date."""
        def read(spec):
            if isinstance(spec, (list, tuple)):
                return stamp(0.1)
            if str(spec).endswith("feature_table.meta.json"):
                return '{"rows": 43348, "newest_record": "%s"}' % newest
            return None
        return read

    def _record(self, newest_finished, pending=None):
        entries = [{"date": newest_finished, "result": {"res": "H"}}]
        if pending:
            entries.append({"date": pending, "result": None})
        return lambda path: ('{"entries": %s}' % json.dumps(entries) if path.endswith("record.json") else None)

    def _source(self, newest):
        """The date the source files themselves publish."""
        from datetime import date as _date
        y, m, d = (int(x) for x in newest.split("-"))
        return lambda now=None: _date(y, m, d)

    def test_a_table_one_day_behind_the_source_shouts(self):
        # the Dec 18 case: the source had the 18th, the table's newest row was the 17th
        code = store_alarm.check(now=NOW, read=self._read("2026-12-17"), write=self._write,
                                 read_local=self._record("2026-12-18"), notify=True,
                                 fetch_newest=self._source("2026-12-18"))
        self.assertEqual(code, 1)
        kinds = [s[0] for s in self.shouts]
        self.assertIn("freshness", kinds)
        fresh = [s for s in self.shouts if s[0] == "freshness"][0]
        self.assertTrue(any("source has published" in line for line in fresh[2]))
        self.assertNotIn("2026-12-18", fresh[1], "the title is the dedupe key and carries no numbers")

    def test_a_table_level_with_the_source_is_quiet(self):
        code = store_alarm.check(now=NOW, read=self._read("2026-12-18"), write=self._write,
                                 read_local=self._record("2026-12-18"), notify=True,
                                 fetch_newest=self._source("2026-12-18"))
        self.assertEqual(code, 0)
        self.assertEqual([s for s in self.shouts if s[0] == "freshness"], [])

    def test_a_source_behind_our_record_is_not_an_alarm(self):
        # ESPN can know a result a day before football-data writes it: that gap is not our failure
        code = store_alarm.check(now=NOW, read=self._read("2026-12-17"), write=self._write,
                                 read_local=self._record("2026-12-19"), notify=True,
                                 fetch_newest=self._source("2026-12-17"))
        self.assertEqual(code, 0)
        self.assertEqual([s for s in self.shouts if s[0] == "freshness"], [])

    def test_a_frozen_source_is_named_as_the_cause(self):
        # a matchday finished on the 10th, the source has not been rewritten since the 8th, and the
        # leagues play again on the 16th: a rewrite was owed and never came
        frozen = NOW - timedelta(days=6)
        code = store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                                 read_local=self._record("2026-12-10", pending="2026-12-16"), notify=True,
                                 fetch=lambda now=None: frozen)
        self.assertEqual(code, 1)
        fresh = [s for s in self.shouts if s[0] == "freshness"][0]
        self.assertTrue(any("football-data.co.uk" in line for line in fresh[2]))
        self.assertTrue(any("last finished match 2026-12-10" in line for line in fresh[2]),
                        "the alarm has to carry the calendar that made it fire")

    def test_the_public_line_names_the_frozen_source(self):
        # the public issue used to say "newest finished match in our record" whatever had happened,
        # so a stalled source read as if our build had fallen behind the record
        frozen = NOW - timedelta(days=6)
        store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                          read_local=self._record("2026-12-10", pending="2026-12-16"), notify=True,
                          fetch=lambda now=None: frozen)
        fresh = [s for s in self.shouts if s[0] == "freshness"][0]
        public = " ".join(fresh[3] or [])
        self.assertIn("football-data.co.uk", public)
        self.assertNotIn("our record", public)

    def test_a_break_with_no_matches_suppresses_the_source_alarm(self):
        # the 22-25 December case: no match in the five leagues, so no rewrite is owed and a quiet
        # source is not a stopped one. A fixed age limit fired straight through this.
        frozen = NOW - timedelta(days=6)
        code = store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                                 read_local=self._record("2026-12-10"), notify=True,
                                 fetch=lambda now=None: frozen)
        self.assertEqual(code, 0)
        self.assertEqual([s for s in self.shouts if s[0] == "freshness"], [])

    def test_a_source_that_covered_the_match_day_is_quiet(self):
        # rewritten the evening of the matchday: the results are in, nothing is owed
        from datetime import datetime as _dt
        covered = _dt(2026, 12, 10, 23, 0, tzinfo=timezone.utc)
        code = store_alarm.check(now=NOW, read=self._read("2026-12-10"), write=self._write,
                                 read_local=self._record("2026-12-10", pending="2026-12-16"), notify=True,
                                 fetch=lambda now=None: covered, fetch_newest=self._source("2026-12-10"))
        self.assertEqual(code, 0)
        self.assertEqual([s for s in self.shouts if s[0] == "freshness"], [])

    def test_a_pass_without_reasking_the_source_does_not_crash(self):
        # the state file holds source_newest_day as a date string, and a pass inside the 6h recheck
        # window skips the network: that mix of a parsed datetime and the table's datetime raised
        # TypeError and silenced the freshness check for hours on 24 December.
        previous = {"freshness": {"source_newest_day": "2026-12-10",
                                  "source_newest_checked_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  "source_last_moved": "2026-12-10T23:00:00Z",
                                  "source_checked_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ")}}
        fresh = store_alarm.freshness(NOW, read=self._read("2026-12-10"),
                                      read_local=self._record("2026-12-10", pending="2026-12-16"),
                                      previous=previous)
        self.assertEqual(fresh["gap_h"], 0.0)
        self.assertFalse(fresh["stale"])

    def test_a_missing_source_date_leaves_the_comparison_unjudged(self):
        code = store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                                 read_local=lambda path: None, notify=True,
                                 fetch_newest=lambda now=None: None)
        self.assertEqual(code, 0, "no source date to compare against is not evidence of a stall")

    def test_the_verdict_is_recorded_in_the_state_file(self):
        store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                          read_local=self._record("2026-12-18"), notify=True,
                          fetch_newest=self._source("2026-12-18"))
        self.assertTrue(self.written)
        record = json.loads(self.written[-1][1])
        self.assertEqual(record["state"], "stale")
        self.assertTrue(record["fresh_stale"])
        self.assertEqual(record["freshness"]["table_newest"], "2026-12-14")
        self.assertEqual(record["freshness"]["gap_h"], 96.0)
        self.assertEqual(record["freshness"]["source_newest_day"], "2026-12-18")


class LeagueByLeagueSourceGate(unittest.TestCase):
    """A league is judged against its own file, not against the healthiest one of the five."""

    def setUp(self):
        self.shouts = []
        self._shout = store_alarm.alerts.shout
        self._clear = store_alarm.alerts.clear_alarm
        self._read_file = store_alarm.lab_run.read_file
        store_alarm.alerts.shout = lambda kind, title, lines, force=False, public_lines=None: (
            self.shouts.append((kind, title, lines, public_lines)) or ("opened", "url"))
        store_alarm.alerts.clear_alarm = lambda kind, match: []
        store_alarm.lab_run.read_file = lambda path: None

    def tearDown(self):
        store_alarm.alerts.shout = self._shout
        store_alarm.alerts.clear_alarm = self._clear
        store_alarm.lab_run.read_file = self._read_file

    def _read(self, newest):
        def read(spec):
            return stamp(1)
        return read

    def _write(self, *args, **kwargs):
        return None

    def _record(self, rows):
        def read(path):
            if not path.endswith("record.json"):
                return None
            return json.dumps({"entries": rows})
        return read

    def _leagues(self, **days):
        from datetime import date as _date
        return lambda now=None: {k: _date(*[int(x) for x in v.split("-")]) for k, v in days.items()}

    def test_the_league_that_did_not_publish_is_the_one_named(self):
        # England's file carries the 10th, Italy's stops at the 6th, and our record has a settled
        # Serie A match on the 10th: Italy is the gap, England is not.
        rows = [{"date": "2026-12-10", "competition": "الدوري الإنجليزي", "result": {"res": "H"}},
                {"date": "2026-12-10", "competition": "الدوري الإيطالي (سيري آ)", "result": {"res": "A"}},
                {"date": "2026-12-16", "competition": "الدوري الإنجليزي", "result": None}]
        code = store_alarm.check(now=NOW, read=self._read("2026-12-10"), write=self._write,
                                 read_local=self._record(rows), notify=True,
                                 fetch_league=self._leagues(E0="2026-12-10", I1="2026-12-06"))
        self.assertEqual(code, 1)
        fresh = [s for s in self.shouts if s[0] == "freshness"][0]
        text = " ".join(fresh[2])
        self.assertIn("I1", text)
        self.assertNotIn("E0", text, "a league that published is not the alarm")

    def test_every_league_covered_is_quiet_even_when_the_files_are_days_old(self):
        # the 22-25 December shape: nothing was played, so nothing is owed and age is not a verdict
        rows = [{"date": "2026-12-10", "competition": "الدوري الإنجليزي", "result": {"res": "H"}},
                {"date": "2026-12-16", "competition": "الدوري الإنجليزي", "result": None}]
        code = store_alarm.check(now=NOW, read=self._read("2026-12-10"), write=self._write,
                                 read_local=self._record(rows), notify=True,
                                 fetch_league=self._leagues(E0="2026-12-10", SP1="2026-12-09"))
        self.assertEqual(code, 0)
        self.assertEqual([s for s in self.shouts if s[0] == "freshness"], [])

    def test_a_matchday_inside_the_owed_window_is_not_an_alarm_yet(self):
        # the source writes results the same evening; an hour after the matchday is not a stall
        rows = [{"date": "2026-12-14", "competition": "الدوري الإنجليزي", "result": {"res": "H"}},
                {"date": "2026-12-20", "competition": "الدوري الإنجليزي", "result": None}]
        code = store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                                 read_local=self._record(rows), notify=True,
                                 fetch_league=self._leagues(E0="2026-12-13"))
        self.assertEqual(code, 0)

    def test_a_record_without_competitions_still_uses_the_calendar_rule(self):
        # older record shapes have no competition field: the per-league map is empty and the
        # aggregate rule has to keep working rather than silently judging nothing
        frozen = NOW - timedelta(days=6)
        code = store_alarm.check(now=NOW, read=self._read("2026-12-14"), write=self._write,
                                 read_local=self._record([{"date": "2026-12-10", "result": {"res": "H"}},
                                                          {"date": "2026-12-16", "result": None}]),
                                 notify=True, fetch=lambda now=None: frozen,
                                 fetch_league=lambda now=None: {})
        self.assertEqual(code, 1)
        fresh = [s for s in self.shouts if s[0] == "freshness"][0]
        self.assertTrue(any("football-data.co.uk" in line for line in fresh[2]))

    def test_the_verdict_carries_both_sides_per_league(self):
        rows = [{"date": "2026-12-10", "competition": "الدوري الإنجليزي", "result": {"res": "H"}}]
        fresh = store_alarm.freshness(NOW, read=self._read("2026-12-10"),
                                      read_local=self._record(rows), previous=None,
                                      fetch_league=self._leagues(E0="2026-12-10"))
        self.assertEqual(fresh["source_newest_by_league"], {"E0": "2026-12-10"})
        self.assertEqual(fresh["record_newest_by_league"], {"E0": "2026-12-10"})
        self.assertEqual(fresh["league_gaps"], [])


if __name__ == "__main__":
    unittest.main()


class HeartbeatBehindItsFile(unittest.TestCase):
    """A marker that stops while its file keeps moving is the failure that hid on 31 December.

    team_summary.json was rebuilt at 15:30Z and its heartbeat still said the day before, so the
    store looked stopped to one reader and healthy to another. The two stamps are compared here,
    not their age: a quiet source is the other alarm's job.
    """

    def test_a_heartbeat_a_day_behind_its_file_is_an_alarm(self):
        beats = {"data_private/heartbeat/lab_summary.json": "2026-12-30T15:56:42Z",
                 "data_private/team_summary.json": "2026-12-31T15:30:40Z"}
        rows = store_alarm.heartbeat_lag(NOW, read=lambda spec: beats.get(spec[0]))
        row = [r for r in rows if r["store"] == "heartbeat:team_summary"][0]
        self.assertTrue(row["stale"])
        self.assertAlmostEqual(row["lag_h"], 23.6, places=1)

    def test_a_heartbeat_within_the_limit_is_quiet(self):
        beats = {"data_private/heartbeat/lab_egypt.json": "2026-12-31T12:00:00Z",
                 "data_private/egyptian_league/_state.json": "2026-12-31T14:00:00Z"}
        rows = store_alarm.heartbeat_lag(NOW, read=lambda spec: beats.get(spec[0]))
        row = [r for r in rows if r["store"] == "heartbeat:egyptian_league"][0]
        self.assertFalse(row["stale"])
        self.assertAlmostEqual(row["lag_h"], 2.0, places=1)

    def test_a_missing_stamp_is_not_judged(self):
        rows = store_alarm.heartbeat_lag(NOW, read=lambda spec: None)
        self.assertEqual(rows, [])

    def test_the_lag_reaches_the_alarm_body(self):
        beats = {"data_private/heartbeat/lab_summary.json": "2026-12-30T15:56:42Z",
                 "data_private/team_summary.json": "2026-12-31T15:30:40Z"}

        def read(spec):
            if spec[0] in beats:
                return beats[spec[0]]
            return stamp(0.1)

        shouts = []
        _shout = store_alarm.alerts.shout
        store_alarm.alerts.shout = lambda kind, title, lines, force=False, public_lines=None: (
            shouts.append((kind, lines)) or ("opened", "url"))
        try:
            code = store_alarm.check(now=NOW, read=read, write=lambda *a: None, notify=True)
        finally:
            store_alarm.alerts.shout = _shout
        self.assertEqual(code, 1)
        self.assertTrue(any("heartbeat:team_summary" in line and "behind" in line
                            for _kind, lines in shouts for line in lines))
