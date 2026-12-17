# -*- coding: utf-8 -*-
"""Raise the alarm when one of our stores stops being written.

The rule behind it: our own recorded data is the asset every model trains on, and a collection that
stops silently is worse than one that stops loudly. store_health.py already knows which store is
stale, but the only thing that ran it was a workflow in the private lab repo, and that repo has no
Actions minutes left: every run there starts zero steps, so the alarm could never fire. This puts
the same judgement inside the loop that is already running, on the alarm path it already uses.

Two things come out of every check:
  - one line in the collector log, counts only, so the stop is visible in the run anyone reads
  - data_private/heartbeat/store_alarm.json, a durable record of the last verdict, written through
    the contents API (the same call the collectors already use) and only when the verdict changes,
    so a quiet store does not add a commit every half hour

No issues, no workflow files: the token we hold can write contents and cannot touch either.

  python tools/store_alarm.py check                 -> judge every store, record the verdict
  python tools/store_alarm.py check --dry-run       -> judge, print, write nothing
  python tools/store_alarm.py check --simulate egyptian_league=9
                                                    -> pretend that store is 9 hours old
"""
import json
import sys
from datetime import datetime, timedelta, timezone

import alerts
import lab_run

# One row per store we own: the file and key that hold its collector's own last-run stamp, and how
# long that stamp may go without moving before the store counts as stopped. The limits come from
# tools/store_health.py in the lab repo; they are generous on purpose, so a slow slot is not an
# alarm and only a real stop is.
STORES = [
    ("egyptian_league", ["data_private/egyptian_league/_state.json", "last_run_utc"], 6, "hourly, forward only"),
    ("sportmonks", ["data_private/sportmonks/_state.json", "last_run_utc"], 8, "lineups and absences"),
    ("fotmob", ["data_private/fotmob/_runs.jsonl", "run_at"], 8, "absences are unrecoverable if a window is missed"),
    ("team_summary", ["data_private/team_summary.json", "generated_at"], 26, "rebuilt in the daily run"),
    ("365scores", ["data_private/365scores/_runs.jsonl", "run_at"], 36, "Egyptian Premier League"),
    ("apifootball", ["data_private/apifootball/state/calls.jsonl", "ts"], 36, "backfill, manual cover until its env line"),
    ("feature_table", ["data_private/feature_table/_runs.jsonl", "run_at"], 48, "rebuilt from the raw stores"),
    ("store_backup", ["data_private/heartbeat/store_backup.json", "run_at"], 36, "the backup ref"),
    ("lab", ["data_private/heartbeat/lab.json", "last_run_utc"], 3, "the site's own lab cron"),
    ("copa", ["data_private/copa/state.json", "last_run"], 8, "cup results, storage and display only"),
]

STATE_PATH = "data_private/heartbeat/store_alarm.json"
# ثابت من غير أي عدد جوّاه: العنوان هو مفتاح منع التكرار في alerts.shout، ولو فيه عدد
# كل تشغيلة كانت هتفتح issue جديد.
STORE_ALARM_TITLE = "a store stopped being written"
# a store that is already stale gets its record refreshed this often, so the file keeps a current age
REFRESH_MINUTES = 60


def iso(dt):
    """A full UTC stamp. lab_run.stamp() prints the time only, which is fine in a log and useless
    in a record that has to survive the night."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def judge(now, read=None, simulate=None):
    """One row per store: name, last stamp, age in hours, limit, whether it counts as stopped."""
    read = read or lab_run.read_value
    simulate = simulate or {}
    rows = []
    for name, spec, limit_h, note in STORES:
        if name in simulate:
            last = now - timedelta(hours=simulate[name])
        else:
            last = parse(read(spec))
        age = (now - last).total_seconds() / 3600 if last else None
        rows.append({"store": name, "last": last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else None,
                     "age_h": round(age, 1) if age is not None else None,
                     "limit_h": limit_h, "stale": last is None or age > limit_h, "note": note})
    return rows


def _previous():
    raw = lab_run.read_file(STATE_PATH)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _should_write(previous, stale_names, now):
    if previous is None:
        return True
    if sorted(previous.get("stale") or []) != sorted(stale_names):
        return True
    if not stale_names:
        return False
    checked = parse(previous.get("checked_at"))
    return checked is None or (now - checked) > timedelta(minutes=REFRESH_MINUTES)


def _notify(stale, rows):
    """Tell a person, not only the log.

    The verdict used to end at a JSON file and one line in a public log nobody reads, which is the
    same silence this alarm exists to break. The loop already owns an alarm path - alerts.shout
    opens one issue in the private repo and bumps it at most once per cooldown - so a stopped store
    now reaches someone. Recovery closes the issue again: an alarm left open after the fix teaches
    people to ignore alarms.
    """
    try:
        if stale:
            lines = ["%d of %d stores stopped being written:" % (len(stale), len(rows)), ""]
            for r in stale:
                lines.append("- `%s`: last run %s, limit %dh (%s)" % (
                    r["store"],
                    "%.1fh old" % r["age_h"] if r["age_h"] is not None else "never recorded",
                    r["limit_h"], r["note"]))
            lines.append("")
            lines.append("Judged from the public collector loop: the private repo's store-health "
                         "workflow cannot run while that repo has no Actions minutes.")
            # store names and ages only: safe for the public repo if the alarm has to land there
            public = ["%d of %d stores stopped being written: %s" % (
                len(stale), len(rows),
                ", ".join("%s (%s)" % (r["store"], "%.0fh" % r["age_h"] if r["age_h"] is not None
                          else "never") for r in stale))]
            return alerts.shout("store", STORE_ALARM_TITLE, lines, public_lines=public)
        return alerts.clear_alarm("store", lambda title: title == STORE_ALARM_TITLE)
    except Exception as exc:  # noqa: BLE001 - the alarm must never stop the collector
        print("store alarm could not be raised: %s: %s" % (type(exc).__name__, str(exc)[:120]), flush=True)
        return None


def check(now=None, read=None, write=None, simulate=None, dry_run=False, notify=True):
    """Judge every store, say so in one line per stopped store, and record the verdict."""
    now = now or datetime.now(timezone.utc)
    rows = judge(now, read=read, simulate=simulate)
    stale = [r for r in rows if r["stale"]]
    for r in stale:
        print("%s store ALARM %s: last run %s, limit %dh, %s"
              % (lab_run.stamp(now), r["store"],
                 "%.1fh old" % r["age_h"] if r["age_h"] is not None else "never recorded",
                 r["limit_h"], r["note"]), flush=True)
    if stale:
        print("%s store check: %d of %d stores stopped (%s)"
              % (lab_run.stamp(now), len(stale), len(rows), ", ".join(r["store"] for r in stale)),
              flush=True)
    else:
        print("%s store check: %d stores ok" % (lab_run.stamp(now), len(rows)), flush=True)

    if not dry_run:
        previous = _previous()
        if _should_write(previous, [r["store"] for r in stale], now):
            names = [r["store"] for r in stale]
            same_as_before = bool(previous) and sorted(previous.get("stale") or []) == sorted(names)
            record = {
                "checked_at": iso(now),
                "state": "stale" if stale else "ok",
                "stale": names,
                "first_seen": ((previous or {}).get("first_seen") if same_as_before else iso(now))
                if stale else None,
                "stores": {r["store"]: {"last": r["last"], "age_h": r["age_h"], "limit_h": r["limit_h"]}
                           for r in rows},
                "simulated": sorted(simulate or {}),
            }
            message = ("store alarm: %s stopped (%s)" % (len(stale), ", ".join(r["store"] for r in stale))
                       if stale else "store alarm: every store is writing")
            (write or lab_run.put_file)(STATE_PATH, json.dumps(record, ensure_ascii=False, indent=1) + "\n",
                                        message)
        if notify:
            _notify(stale, rows)
    return 1 if stale else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = argv[0] if argv else "check"
    if mode != "check":
        print("usage: store_alarm.py check [--dry-run] [--simulate name=hours,...]")
        return 2
    dry_run = "--dry-run" in argv
    simulate = {}
    for i, arg in enumerate(argv):
        if arg == "--simulate" and i + 1 < len(argv):
            for part in argv[i + 1].split(","):
                if "=" in part:
                    name, hours = part.split("=", 1)
                    simulate[name.strip()] = float(hours)
    return check(simulate=simulate, dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
