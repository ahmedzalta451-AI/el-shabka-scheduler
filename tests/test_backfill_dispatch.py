"""Proof for the fotmob-backfill fallback dispatcher (tools/collect.py + tools/alerts.py).

A fake clock and a synthetic run list, no network: every row of the decision table the design
names, plus the dispatch itself and the alarm that fires when a slot ends with two failures.

  python3 -m unittest discover -s tests -v
"""
import base64
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import alerts  # noqa: E402
import collect  # noqa: E402

UTC = timezone.utc
CLOCK = datetime(2026, 12, 7, 16, 27, tzinfo=UTC)   # ten minutes past the 16:17Z slot

# a stand-in for tools/backfill_leagues.py in the lab repo: two leagues, two seasons
SCRIPT = """LEAGUES = {"47": "premier-league", "87": "laliga"}
SEASONS = ["2022/2023", "2023/2024"]
"""
ALL_DONE = json.dumps({"done": ["premier-league:2022/2023", "premier-league:2023/2024",
                                "laliga:2022/2023", "laliga:2023/2024"]})


def run(run_id, created, status="completed", conclusion="success", event="schedule"):
    """One row of GitHub's run list, with the fields the dispatcher reads."""
    return {"id": run_id, "status": status, "conclusion": conclusion,
            "created_at": created, "event": event}


class SlotTests(unittest.TestCase):
    def test_before_the_first_fire_the_due_slot_is_last_night(self):
        self.assertEqual(alerts.backfill_slot(datetime(2026, 12, 7, 0, 5, tzinfo=UTC)),
                         datetime(2026, 12, 6, 20, 17, tzinfo=UTC))

    def test_a_slot_that_has_not_come_yet_is_not_due(self):
        # 16:17Z has not arrived, so the slot to answer for is 12:17Z
        self.assertEqual(alerts.backfill_slot(datetime(2026, 12, 7, 16, 10, tzinfo=UTC)),
                         datetime(2026, 12, 7, 12, 17, tzinfo=UTC))

    def test_ten_minutes_past_a_slot_that_slot_is_due(self):
        self.assertEqual(alerts.backfill_slot(CLOCK), datetime(2026, 12, 7, 16, 17, tzinfo=UTC))


class DecisionTests(unittest.TestCase):
    def test_no_run_for_the_slot_dispatches(self):
        self.assertEqual(alerts.backfill_decision([], now=CLOCK),
                         ("dispatch", "no run for the 16:17Z slot"))

    def test_a_green_run_for_the_slot_skips(self):
        action, reason = alerts.backfill_decision(
            [run(1, "2026-12-07T16:18:00Z")], now=CLOCK)
        self.assertEqual(action, "skip")
        self.assertIn("16:17Z", reason)

    def test_a_queued_run_waits(self):
        action, reason = alerts.backfill_decision(
            [run(1, "2026-12-07T16:18:00Z", status="queued", conclusion=None)], now=CLOCK)
        self.assertEqual(action, "wait")
        self.assertIn("queued", reason)

    def test_a_running_run_waits(self):
        action, reason = alerts.backfill_decision(
            [run(1, "2026-12-07T16:18:00Z", status="in_progress", conclusion=None)], now=CLOCK)
        self.assertEqual(action, "wait")
        self.assertIn("in_progress", reason)

    def test_a_failed_run_dispatches_one_retry(self):
        action, reason = alerts.backfill_decision(
            [run(1, "2026-12-07T16:18:00Z", conclusion="failure")], now=CLOCK)
        self.assertEqual(action, "dispatch")
        self.assertIn("retrying once", reason)

    def test_a_cancelled_run_alone_dispatches_one_retry(self):
        action, _ = alerts.backfill_decision(
            [run(1, "2026-12-07T16:18:00Z", conclusion="cancelled")], now=CLOCK)
        self.assertEqual(action, "dispatch")

    def test_two_failures_are_exhausted(self):
        action, reason = alerts.backfill_decision(
            [run(2, "2026-12-07T16:24:00Z", conclusion="cancelled"),
             run(1, "2026-12-07T16:18:00Z", conclusion="failure")], now=CLOCK)
        self.assertEqual(action, "exhausted")
        self.assertIn("2 attempt(s)", reason)

    def test_the_previous_slots_run_does_not_cover_this_slot(self):
        action, _ = alerts.backfill_decision(
            [run(1, "2026-12-07T12:20:00Z")], now=CLOCK)
        self.assertEqual(action, "dispatch")

    def test_a_long_run_from_the_previous_slot_is_left_alone(self):
        # 12:18Z run still going at 16:27Z: nothing to fix, and a dispatch would only queue
        action, reason = alerts.backfill_decision(
            [run(1, "2026-12-07T12:18:00Z", status="in_progress", conclusion=None)], now=CLOCK)
        self.assertEqual(action, "wait")
        self.assertIn("in_progress", reason)

    def test_a_failed_retry_after_a_green_run_is_not_exhausted(self):
        # a green run for the slot wins over any number of later failures
        action, _ = alerts.backfill_decision(
            [run(3, "2026-12-07T16:30:00Z", conclusion="failure"),
             run(2, "2026-12-07T16:24:00Z", conclusion="failure"),
             run(1, "2026-12-07T16:18:00Z")], now=CLOCK)
        self.assertEqual(action, "skip")


class DispatcherTests(unittest.TestCase):
    """maybe_backfill against a fake GitHub and a fake clock."""

    def setUp(self):
        self.runs = []
        self.calls = []
        self.shouts = []
        self.printed = []
        self.files = {}          # path -> text, as the lab repo's contents API would serve it
        self._gh = collect.gh
        self._shout = alerts.shout
        self._print = getattr(collect, "print", None)

        def fake_gh(path, method="GET", body=None):
            self.calls.append((method, path, body))
            if path.endswith("/runs?per_page=20"):
                return {"workflow_runs": list(self.runs)}
            if "/contents/" in path:
                rel = path.split("/contents/", 1)[1].split("?")[0]
                if rel not in self.files:
                    raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
                return {"content": base64.b64encode(self.files[rel].encode()).decode(),
                        "encoding": "base64"}
            return {}

        self.fake_gh = fake_gh
        collect.gh = fake_gh
        alerts.shout = lambda kind, title, lines, force=False: (
            self.shouts.append((kind, title)) or ("opened", "https://example/1"))
        collect.print = lambda *a, **k: self.printed.append(" ".join(str(x) for x in a))
        collect._backfill_checked[0] = 0.0

    def tearDown(self):
        collect.gh = self._gh
        alerts.shout = self._shout
        if self._print is None:
            del collect.print
        else:
            collect.print = self._print
        collect._backfill_checked[0] = 0.0

    def dispatches(self):
        return [c for c in self.calls if c[0] == "POST" and c[1].endswith("/dispatches")]

    def test_dispatch_posts_once_on_main_and_prints_one_line(self):
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "dispatch")
        self.assertEqual(self.dispatches(), [
            ("POST", "/repos/%s/actions/workflows/%s/dispatches"
             % (collect.BACKFILL_REPO, collect.BACKFILL_WORKFLOW), {"ref": "main"})])
        self.assertEqual(len(self.printed), 1)
        self.assertIn("dispatched fotmob-backfill", self.printed[0])
        self.assertIn("16:17Z", self.printed[0])

    def test_a_green_run_posts_nothing(self):
        self.runs = [run(1, "2026-12-07T16:18:00Z")]
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "skip")
        self.assertEqual(self.dispatches(), [])
        self.assertEqual(self.shouts, [])
        self.assertEqual(len(self.printed), 1)

    def test_two_failures_shout_and_do_not_dispatch(self):
        self.runs = [run(2, "2026-12-07T16:24:00Z", conclusion="cancelled"),
                     run(1, "2026-12-07T16:18:00Z", conclusion="failure")]
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "exhausted")
        self.assertEqual(self.dispatches(), [])
        self.assertEqual(self.shouts, [("backfill", "fotmob-backfill has no green run for this slot")])
        # ten minutes later the decision has not changed: still no dispatch, and the same alarm
        # title, so alerts.shout keeps it to one issue instead of opening another
        later = CLOCK.replace(minute=37)
        self.assertEqual(collect.maybe_backfill(now=later), "exhausted")
        self.assertEqual(self.dispatches(), [])
        self.assertEqual([t for _, t in self.shouts],
                         ["fotmob-backfill has no green run for this slot"] * 2)

    def test_the_check_is_cached_for_ten_minutes(self):
        collect.maybe_backfill(now=CLOCK)
        collect.maybe_backfill(now=CLOCK.replace(minute=32))   # five minutes later
        reads = [c for c in self.calls if c[1].endswith("/runs?per_page=20")]
        self.assertEqual(len(reads), 1)

    def test_a_dry_run_reads_the_real_list_and_never_posts(self):
        self.assertEqual(collect.maybe_backfill(now=CLOCK, dry_run=True), "dispatch")
        self.assertEqual(self.dispatches(), [])
        self.assertIn("would dispatch fotmob-backfill", self.printed[-1])

    def test_a_failed_check_is_retried_on_the_next_check(self):
        # the caller shouts when the check raises; the cache must not wedge the slot forever
        def broken(path, method="GET", body=None):
            raise RuntimeError("gh is down")
        collect.gh = broken
        with self.assertRaises(RuntimeError):
            collect.maybe_backfill(now=CLOCK)
        collect.gh = self.fake_gh
        self.assertIsNone(collect.maybe_backfill(now=CLOCK.replace(minute=32)))  # cached
        self.assertEqual(collect.maybe_backfill(now=CLOCK.replace(minute=37)), "dispatch")


class GateTests(unittest.TestCase):
    """The completeness gate: nothing runs while every league-season is captured."""

    def test_expected_leagues_and_seasons_come_from_the_script(self):
        self.assertEqual(alerts.backfill_expected(SCRIPT),
                         ["premier-league:2022/2023", "premier-league:2023/2024",
                          "laliga:2022/2023", "laliga:2023/2024"])

    def test_expected_is_none_when_the_script_cannot_be_read(self):
        self.assertIsNone(alerts.backfill_expected(""))
        self.assertIsNone(alerts.backfill_expected("this is not python("))
        self.assertIsNone(alerts.backfill_expected("LEAGUES = {}"))

    def test_everything_done_is_finished(self):
        finished, why = alerts.backfill_complete(ALL_DONE, alerts.backfill_expected(SCRIPT))
        self.assertTrue(finished)
        self.assertIn("4 of 4", why)

    def test_a_missing_season_is_not_finished(self):
        state = json.dumps({"done": ["premier-league:2022/2023"]})
        finished, why = alerts.backfill_complete(state, alerts.backfill_expected(SCRIPT))
        self.assertFalse(finished)
        self.assertIn("3 of 4", why)

    def test_a_new_season_in_the_script_reopens_the_backfill(self):
        script = SCRIPT.replace('"2023/2024"]', '"2023/2024", "2026/2027"]')
        finished, why = alerts.backfill_complete(ALL_DONE, alerts.backfill_expected(script))
        self.assertFalse(finished)
        self.assertIn("2 of 6", why)

    def test_an_unreadable_or_missing_state_is_not_finished(self):
        expected = alerts.backfill_expected(SCRIPT)
        for state in (None, "", "not json"):
            finished, why = alerts.backfill_complete(state, expected)
            self.assertFalse(finished, state)
            self.assertIn("could not be read", why)
        # readable but not the shape we expect: still not finished, still fails open
        for state in ("[]", '{"done": "premier-league:2022/2023"}', '{"done": []}'):
            finished, why = alerts.backfill_complete(state, expected)
            self.assertFalse(finished, state)
            self.assertIn("league-seasons left", why)

    def test_an_unreadable_script_is_not_finished(self):
        finished, why = alerts.backfill_complete(ALL_DONE, None)
        self.assertFalse(finished)
        self.assertIn("could not be read", why)


class GateInDispatcherTests(DispatcherTests):
    """The gate as the collector actually meets it, with the state and script files served."""

    def test_complete_state_does_nothing_and_says_why(self):
        self.files = {alerts.BACKFILL_SCRIPT_PATH: SCRIPT,
                      alerts.BACKFILL_STATE_PATH: ALL_DONE}
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "complete")
        self.assertEqual(self.dispatches(), [])
        self.assertEqual(self.shouts, [])
        self.assertEqual(len(self.printed), 1)
        self.assertIn("backfill complete", self.printed[0])
        self.assertIn("every league-season is done (4 of 4)", self.printed[0])
        # the run list is not even read: nothing about slots matters while the work is finished
        self.assertEqual([c for c in self.calls if c[1].endswith("/runs?per_page=20")], [])

    def test_a_missing_state_file_still_dispatches(self):
        # the failure mode that matters: no state, so assume the work is not done
        self.files = {alerts.BACKFILL_SCRIPT_PATH: SCRIPT}
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "dispatch")
        self.assertEqual(len(self.dispatches()), 1)
        self.assertIn("could not be read", self.printed[0])

    def test_an_unparseable_script_still_dispatches(self):
        self.files = {alerts.BACKFILL_SCRIPT_PATH: "oops(", alerts.BACKFILL_STATE_PATH: ALL_DONE}
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "dispatch")
        self.assertEqual(len(self.dispatches()), 1)

    def test_a_green_run_line_is_told_apart_from_the_gate(self):
        self.files = {alerts.BACKFILL_SCRIPT_PATH: SCRIPT,
                      alerts.BACKFILL_STATE_PATH: json.dumps({"done": ["premier-league:2022/2023"]})}
        self.runs = [run(1, "2026-12-07T16:18:00Z")]
        self.assertEqual(collect.maybe_backfill(now=CLOCK), "skip")
        self.assertIn("backfill skip", self.printed[0])
        self.assertIn("3 of 4 league-seasons left", self.printed[0])
        self.assertNotIn("backfill complete", self.printed[0])


class ShoutOnceTests(unittest.TestCase):
    """The alarm for a dead slot opens one issue, not one per five-minute check."""

    def setUp(self):
        self.now = [CLOCK]
        self.issues = []
        self.requests = []
        self._api = alerts.api
        self._now = alerts._now

        def fake_api(path, method="GET", body=None, token=None):
            self.requests.append((method, path, body))
            if method == "GET" and path.endswith("/issues?state=open&per_page=100"):
                return [dict(i) for i in self.issues]
            if method == "POST" and path.endswith("/issues"):
                issue = {"number": len(self.issues) + 1, "title": body["title"],
                         "html_url": "https://example/%d" % (len(self.issues) + 1),
                         "comments": []}
                self.issues.append(issue)
                return issue
            if "/comments" in path:
                number = int(path.split("/issues/")[1].split("/")[0])
                comments = self.issues[number - 1]["comments"]
                if method == "GET":
                    return [{"created_at": c} for c in comments]
                comments.append(alerts._stamp())
                return {}
            return {}

        alerts.api = fake_api
        alerts._now = lambda: self.now[0]

    def tearDown(self):
        alerts.api = self._api
        alerts._now = self._now

    def test_repeated_shouts_keep_one_open_issue(self):
        actions = [alerts.shout("backfill", "fotmob-backfill has no green run for this slot",
                                ["- x"])[0]]
        for minute in (32, 37, 42, 47, 52):
            self.now[0] = CLOCK.replace(minute=minute)
            actions.append(alerts.shout("backfill", "fotmob-backfill has no green run for this slot",
                                        ["- x"])[0])
        self.assertEqual(actions[0], "opened")
        self.assertTrue(all(a in ("bumped", "kept") for a in actions[1:]), actions)
        # one issue for the whole slot, and at most the one comment the open issue had room for
        self.assertEqual(len(self.issues), 1)
        self.assertEqual(len(self.issues[0]["comments"]), 1)
        opened = [r for r in self.requests if r[0] == "POST" and r[1].endswith("/issues")]
        self.assertEqual(len(opened), 1)

    def test_an_hour_later_it_bumps_the_same_issue(self):
        alerts.shout("backfill", "fotmob-backfill has no green run for this slot", ["- x"])
        self.now[0] = CLOCK.replace(hour=23, minute=30)   # past the six-hour cooldown
        action, _ = alerts.shout("backfill", "fotmob-backfill has no green run for this slot", ["- x"])
        self.assertEqual(action, "bumped")
        self.assertEqual(len(self.issues), 1)


if __name__ == "__main__":
    unittest.main()
