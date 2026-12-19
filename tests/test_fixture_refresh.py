"""Tests for the daily fixture catch-up in tools/collect.py.

Run with: python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
sys.path.insert(0, TOOLS)

import collect  # noqa: E402

UTC = timezone.utc


def git(path, *args):
    return subprocess.run(["git", "-C", path] + list(args), capture_output=True, text=True, check=True)


class FixtureRefreshSlotTests(unittest.TestCase):
    def setUp(self):
        self.done_day = collect._fixture_refresh_done_day[0]
        self.attempt_day = collect._fixture_refresh_attempt_day[0]
        self.attempts = collect._fixture_refresh_attempts[0]
        collect._fixture_refresh_done_day[0] = None
        collect._fixture_refresh_attempt_day[0] = None
        collect._fixture_refresh_attempts[0] = 0

    def tearDown(self):
        collect._fixture_refresh_done_day[0] = self.done_day
        collect._fixture_refresh_attempt_day[0] = self.attempt_day
        collect._fixture_refresh_attempts[0] = self.attempts

    def test_slot_is_19_cairo_and_has_a_15_minute_window_across_dst(self):
        self.assertFalse(collect.fixture_refresh_due(datetime(2026, 12, 19, 16, 59, tzinfo=UTC)))
        self.assertTrue(collect.fixture_refresh_due(datetime(2026, 12, 19, 17, 0, tzinfo=UTC)))
        self.assertTrue(collect.fixture_refresh_due(datetime(2026, 12, 19, 17, 14, tzinfo=UTC)))
        self.assertFalse(collect.fixture_refresh_due(datetime(2026, 12, 19, 17, 15, tzinfo=UTC)))
        self.assertTrue(collect.fixture_refresh_due(datetime(2026, 7, 19, 16, 0, tzinfo=UTC)))
        self.assertFalse(collect.fixture_refresh_due(datetime(2026, 7, 19, 17, 0, tzinfo=UTC)))

    def test_success_runs_once_per_cairo_day(self):
        now = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)
        with patch.object(collect, "refresh_fixtures", return_value=True) as refresh:
            self.assertTrue(collect.maybe_refresh_fixtures(now))
            self.assertIsNone(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 5, tzinfo=UTC)))
            self.assertEqual(refresh.call_count, 1)

    def test_one_failure_gets_one_retry_inside_the_window(self):
        with patch.object(collect, "refresh_fixtures", side_effect=[False, True]) as refresh:
            self.assertFalse(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 0, tzinfo=UTC)))
            self.assertTrue(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 5, tzinfo=UTC)))
            self.assertIsNone(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 10, tzinfo=UTC)))
            self.assertEqual(refresh.call_count, 2)

    def test_two_failures_stop_retries_for_the_day(self):
        with patch.object(collect, "refresh_fixtures", return_value=False) as refresh:
            self.assertFalse(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 0, tzinfo=UTC)))
            self.assertFalse(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 5, tzinfo=UTC)))
            self.assertIsNone(collect.maybe_refresh_fixtures(datetime(2026, 12, 19, 17, 10, tzinfo=UTC)))
            self.assertEqual(refresh.call_count, 2)


class FixtureRefreshPushRaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fixture-refresh-")
        self.origin = os.path.join(self.tmp, "origin.git")
        self.site = os.path.join(self.tmp, "site")
        self.writer = os.path.join(self.tmp, "writer")
        subprocess.run(["git", "init", "--bare", "-q", self.origin], check=True)
        subprocess.run(["git", "clone", "-q", self.origin, self.site], check=True, capture_output=True)
        git(self.site, "config", "user.email", "fixture-test@example.invalid")
        git(self.site, "config", "user.name", "Fixture Test")
        os.makedirs(os.path.join(self.site, "data"), exist_ok=True)
        os.makedirs(os.path.join(self.site, "scripts"), exist_ok=True)
        with open(os.path.join(self.site, "data", "record.json"), "w", encoding="utf-8") as fh:
            json.dump({"entries": [{"date": "2026-12-18", "home": "Base", "away": "Team",
                                    "result": None}]}, fh)
        script = '''import json
from pathlib import Path
p = Path("data/record.json")
d = json.loads(p.read_text(encoding="utf-8"))
entries = d["entries"]
if not any(e.get("home") == "Late" for e in entries):
    entries.append({"date": "2026-12-21", "home": "Late", "away": "Team", "result": None})
    p.write_text(json.dumps(d), encoding="utf-8")
print("added 1 | already recorded 1")
'''
        with open(os.path.join(self.site, "scripts", "record_fixtures.py"), "w", encoding="utf-8") as fh:
            fh.write(script)
        git(self.site, "add", ".")
        git(self.site, "commit", "-qm", "initial site record")
        git(self.site, "branch", "-M", "main")
        git(self.site, "push", "-q", "origin", "main")
        subprocess.run(["git", "clone", "-q", "-b", "main", self.origin, self.writer], check=True, capture_output=True)
        git(self.writer, "config", "user.email", "result-test@example.invalid")
        git(self.writer, "config", "user.name", "Result Writer")
        self.cwd = os.getcwd()
        os.chdir(self.site)

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retry_rebuilds_on_latest_main_and_preserves_a_concurrent_result(self):
        real_git = collect._git
        injected = {"done": False}

        def write_result_then_run_git(*args, **kwargs):
            if args and args[0] == "push" and not injected["done"]:
                injected["done"] = True
                record_path = os.path.join(self.writer, "data", "record.json")
                with open(record_path, encoding="utf-8") as fh:
                    record = json.load(fh)
                record["entries"][0]["result"] = "2-1"
                with open(record_path, "w", encoding="utf-8") as fh:
                    json.dump(record, fh)
                git(self.writer, "add", "data/record.json")
                git(self.writer, "commit", "-qm", "concurrent result update")
                git(self.writer, "push", "-q", "origin", "main")
            return real_git(*args, **kwargs)

        with patch.object(collect, "_git", side_effect=write_result_then_run_git):
            self.assertTrue(collect.refresh_fixtures())

        with open(os.path.join(self.site, "data", "record.json"), encoding="utf-8") as fh:
            record = json.load(fh)
        by_home = {row["home"]: row for row in record["entries"]}
        self.assertEqual(by_home["Base"]["result"], "2-1")
        self.assertIn("Late", by_home)
        changed = git(self.site, "show", "--pretty=format:", "--name-only", "HEAD").stdout.splitlines()
        self.assertEqual(changed, ["data/record.json"])
        self.assertEqual(git(self.site, "rev-parse", "HEAD").stdout.strip(),
                         git(self.site, "rev-parse", "origin/main").stdout.strip())


if __name__ == "__main__":
    unittest.main()
