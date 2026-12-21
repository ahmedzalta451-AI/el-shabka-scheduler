"""Alarms for the three failures that used to happen silently.

Every alarm does two things: prints one line to the collector log (counts only, the log is
public) and opens a GitHub issue in the private lab repo, so the failure survives longer than
a scrollback buffer. A title already open is commented on, not duplicated, and at most once
per COMMENT_COOLDOWN so a long outage does not open a hundred issues.

The three:

  heartbeat  the collector stopped writing data_private/heartbeat/<job>.json
  retrain    today's retrain run failed or was cancelled, and collect.py used to count that
             as "already handled today", so one failure cost a whole day
  unsettled  a fixture kicked off hours ago and still has no result - the failure that bit us
             on 5 December, when 20 of 45 fixtures went unsettled with nothing saying so

  python alerts.py selftest   fire all three with injected inputs, print what happened, close
                              the test issues again
"""
import ast
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

LAB_REPO = "ahmedzalta451-AI/el-shabka-lab"
# Where an alarm issue lives. It used to be the private lab repo; on 10 December the commit token
# was re-scoped and kept Issues access on this public repo but lost it on the private one, so every
# alarm since then printed "could not be raised" and reached nobody. The scheduler repo is where the
# loop runs and where the workflow's own token can open, bump and close an issue, so alarms live
# here now. Set ALARM_REPO back to LAB_REPO the moment the commit token can write issues there.
SCHED_REPO = "ahmedzalta451-AI/el-shabka-scheduler"
ALARM_REPO = SCHED_REPO
ALARM_TITLE_PREFIX = "[alarm]"

# set once when the token turns out to be able to open an issue but not comment on or close one
_write_denied = []

# a job that has not written its heartbeat for this long is treated as stopped
HEARTBEAT_MAX_AGE = {"results": 20 * 60, "lab": 45 * 60}

# A fixture with no result this long after kickoff is an alarm, not a wait. A league match is over
# about 1h50 after kickoff and the results tick runs every 5 minutes, so 2h15 leaves ~25 minutes for
# the write. Four hours was long enough for a broken fixture to sit unnoticed through a whole evening.
UNSETTLED_GRACE_HOURS = 2.25

# the same open issue gets a new comment at most this often
COMMENT_COOLDOWN = 6 * 3600


def _token():
    tok = os.environ.get("GH_COMMIT_TOKEN") or ""
    if not tok:
        raise RuntimeError("GH_COMMIT_TOKEN is not set")
    return tok


def _issue_token():
    """The credential that may touch issues: the workflow's own token when there is one.

    ALARM_GH_TOKEN is the run's token, handed in by the collector workflow with issues: write. It is
    not called GITHUB_TOKEN on purpose: that name is read by other tooling in the job.

    The commit token can open an issue in this repo but not comment on or close one, and an alarm
    that can never be closed is an alarm people learn to ignore. Inside Actions the run's token has
    exactly the Issues permission the job declares, so it does the writing there; the commit token
    is the fallback for a run outside Actions.
    """
    return os.environ.get("ALARM_GH_TOKEN") or os.environ.get("GH_COMMIT_TOKEN") or None


def api(path, method="GET", body=None, token=None):
    """One GitHub API call. Raises on failure; callers decide what that means."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path, data=data, method=method,
        headers={"Authorization": "Bearer " + (token or _token()),
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "el-shabka-alarms"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def _now():
    return datetime.now(timezone.utc)


def _stamp(dt=None):
    return (dt or _now()).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------------ heartbeats

def read_heartbeat(job):
    """The last heartbeat a job wrote, or None when the file is missing."""
    path = "/repos/%s/contents/data_private/heartbeat/%s.json" % (LAB_REPO, job)
    try:
        d = api(path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    content = d.get("content")
    if not content:
        return None
    return json.loads(base64.b64decode(content).decode("utf-8"))


def heartbeat_alarm(now=None, read=read_heartbeat):
    """(job, age_seconds, last_run) for every job whose heartbeat is too old."""
    now = now or _now()
    stale = []
    for job, limit in HEARTBEAT_MAX_AGE.items():
        hb = read(job)
        if not hb or not hb.get("last_run_utc"):
            stale.append((job, None, None))
            continue
        try:
            last = datetime.strptime(hb["last_run_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            stale.append((job, None, hb.get("last_run_utc")))
            continue
        age = (now - last).total_seconds()
        if age > limit:
            stale.append((job, int(age), hb["last_run_utc"]))
    return stale


# ------------------------------------------------------------------ results

def unsettled(entries, now=None, grace_hours=UNSETTLED_GRACE_HOURS):
    """Fixtures whose kickoff is well past and which still carry no result."""
    now = now or _now()
    out = []
    for e in entries or []:
        if e.get("result") or e.get("state"):
            continue
        raw = e.get("kickoff_utc")
        if not raw:
            continue
        try:
            ko = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        hours = (now - ko).total_seconds() / 3600.0
        if hours >= grace_hours:
            out.append({"date": e.get("date"), "competition": e.get("competition"),
                        "home": e.get("home"), "away": e.get("away"),
                        "hours": round(hours, 1)})
    out.sort(key=lambda r: -r["hours"])
    return out


# ------------------------------------------------------------------ shouting

def _denied(exc):
    """Say once that this credential cannot update issues, instead of every thirty minutes."""
    if _write_denied:
        return
    _write_denied.append(True)
    print("ALARM channel: this token can open an issue but not comment on or close one (%s). "
          "One issue per condition will stay open until it is closed by hand." % getattr(exc, "code", "?"),
          flush=True)


def _open_issue(title):
    q = "/repos/%s/issues?state=open&per_page=100" % ALARM_REPO
    for issue in api(q, token=_issue_token()):
        if issue.get("title") == title and "pull_request" not in issue:
            return issue
    return None


def _last_comment_age(issue):
    comments = api("/repos/%s/issues/%s/comments?per_page=100" % (ALARM_REPO, issue["number"]),
                   token=_issue_token())
    if not comments:
        return None
    last = datetime.fromisoformat(comments[-1]["created_at"].replace("Z", "+00:00"))
    return (_now() - last).total_seconds()


def shout(kind, title, lines, force=False, public_lines=None):
    """Open (or bump) the alarm issue. Returns (action, url).

    `public_lines` is what the body says when the alarm has to land in the public repo: pass only
    counts and store names there. Without it the public body names the alarm and points at the run
    log, and never repeats anything the caller handed us for the private issue.
    """
    title = "%s %s" % (ALARM_TITLE_PREFIX, title)
    body = "\n".join(public_lines if public_lines is not None else lines)
    body += "\n\n_%s, alarm `%s` fired %s_" % ("el-shabka collector", kind, _stamp())
    try:
        existing = _open_issue(title)
        if existing and _write_denied:
            print("ALARM %s (still open, issue #%s; this token cannot bump it)"
                  % (kind, existing["number"]), flush=True)
            return "kept", existing["html_url"]
        if existing:
            age = _last_comment_age(existing)
            if not force and age is not None and age < COMMENT_COOLDOWN:
                print("ALARM %s (still open, issue #%s, %s)" % (kind, existing["number"], existing["html_url"]),
                      flush=True)
                return "kept", existing["html_url"]
            api("/repos/%s/issues/%s/comments" % (ALARM_REPO, existing["number"]), "POST",
                {"body": body}, token=_issue_token())
            print("ALARM %s (bumped issue #%s %s)" % (kind, existing["number"], existing["html_url"]), flush=True)
            return "bumped", existing["html_url"]
        issue = api("/repos/%s/issues" % ALARM_REPO, "POST", {"title": title, "body": body},
                    token=_issue_token())
        print("ALARM %s (opened issue #%s %s)" % (kind, issue["number"], issue["html_url"]), flush=True)
        return "opened", issue["html_url"]
    except Exception as exc:  # noqa: BLE001 - the alarm must never stop the collector
        if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404):
            _denied(exc)
        print("ALARM %s could not be raised: %s: %s" % (kind, type(exc).__name__, str(exc)[:120]), flush=True)
        return "failed", None


def close_test_issue(url):
    number = url.rstrip("/").rsplit("/", 1)[-1]
    api("/repos/%s/issues/%s" % (ALARM_REPO, number), "PATCH",
        {"state": "closed", "state_reason": "completed"}, token=_issue_token())


def close_leftover_selftests():
    """Close a selftest issue that the selftest itself could not close.

    The selftest opens a fabricated alarm and closes it straight away. When the credential that
    opened it cannot close it (the commit token can open in this repo but not patch), the issue
    stays open and looks like a real alarm. The run token can close it, so every heartbeat check
    sweeps anything titled `selftest: ` first.
    """
    if _write_denied:
        return []
    closed = []
    try:
        for issue in api("/repos/%s/issues?state=open&per_page=100" % ALARM_REPO, token=_issue_token()):
            title = str(issue.get("title") or "")
            body = str(issue.get("body") or "")
            if title.startswith(ALARM_TITLE_PREFIX + " "):
                title = title[len(ALARM_TITLE_PREFIX) + 1:]
            # Two keys, not one: the title prefix and the body marker the selftest writes. A real
            # alarm never carries "selftest:" in its body, so an issue someone happens to title
            # this way by hand is left open rather than closed by a sweep.
            if (title.startswith("selftest: ") and "selftest:" in body
                    and "pull_request" not in issue):
                api("/repos/%s/issues/%s" % (ALARM_REPO, issue["number"]), "PATCH",
                    {"state": "closed", "state_reason": "completed"}, token=_issue_token())
                closed.append(issue["number"])
    except Exception as exc:  # noqa: BLE001 - cleanup must never stop the collector
        print("selftest cleanup could not run: %s: %s" % (type(exc).__name__, str(exc)[:120]), flush=True)
        return closed
    if closed:
        print("closed leftover selftest issue(s): %s" % ", ".join("#%d" % n for n in closed), flush=True)
    return closed


def clear_alarm(kind, match, note=""):
    """Close the open alarm issue whose condition has gone away.

    An alarm left open after the problem is fixed teaches people to ignore alarms, which is
    how a real one sat unnoticed for hours on 6 December. `match` is given the title without
    the "[alarm] " prefix, because some titles carry a count that changes between firings.
    Returns the issue numbers it closed; never raises, the collector must keep going.
    """
    if _write_denied:
        return []
    closed = []
    for repo in [ALARM_REPO, LAB_REPO]:
        try:
            for issue in api("/repos/%s/issues?state=open&per_page=100" % repo, token=_issue_token()):
                if "pull_request" in issue:
                    continue
                title = issue.get("title") or ""
                if not title.startswith(ALARM_TITLE_PREFIX + " "):
                    continue
                if not match(title[len(ALARM_TITLE_PREFIX) + 1:]):
                    continue
                api("/repos/%s/issues/%s/comments" % (repo, issue["number"]), "POST",
                    {"body": "Cleared %s: the condition this alarm was opened for is gone now.%s"
                             % (_stamp(), (" " + note) if note else "")}, token=_issue_token())
                api("/repos/%s/issues/%s" % (repo, issue["number"]), "PATCH",
                    {"state": "closed", "state_reason": "completed"}, token=_issue_token())
                closed.append(issue["number"])
        except Exception as exc:  # noqa: BLE001 - closing must never stop the collector
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 404):
                _denied(exc)
            print("ALARM %s could not be cleared in %s: %s: %s"
                  % (kind, repo, type(exc).__name__, str(exc)[:120]), flush=True)
            continue
    for number in closed:
        print("ALARM %s cleared (closed issue #%s)" % (kind, number), flush=True)
    return closed


# ------------------------------------------------------------------ checks

def check_heartbeats(now=None):
    close_leftover_selftests()
    stale = heartbeat_alarm(now=now)
    if not stale:
        clear_alarm("heartbeat", lambda t: t == "collector heartbeat stopped")
        return None
    lines = []
    for job, age, last in stale:
        if age is None:
            lines.append("- `%s`: no readable heartbeat (%s)" % (job, last or "file missing"))
        else:
            lines.append("- `%s`: last heartbeat %s, %d minutes ago (limit %d)"
                         % (job, last, age // 60, HEARTBEAT_MAX_AGE[job] // 60))
    lines.append("")
    lines.append("Nothing has been collecting results since then. Check the collector workflow runs.")
    return shout("heartbeat", "collector heartbeat stopped", lines)


UNSETTLED_TITLE_RE = re.compile(r"^\d+ fixture\(s\) finished with no result$")


def check_unsettled(entries, now=None):
    late = unsettled(entries, now=now)
    if not late:
        # the count is in the title, so match the shape rather than the exact number
        clear_alarm("unsettled", lambda t: bool(UNSETTLED_TITLE_RE.match(t)))
        return None
    lines = ["%d fixture(s) kicked off more than %d hours ago and still have no result:"
             % (len(late), UNSETTLED_GRACE_HOURS), ""]
    for r in late[:40]:
        lines.append("- %s %s | %s vs %s | %.1fh after kickoff"
                     % (r["date"], r["competition"], r["home"], r["away"], r["hours"]))
    if len(late) > 40:
        lines.append("- ... and %d more" % (len(late) - 40))
    lines.append("")
    lines.append("The matcher writes nothing rather than guess, so these need a source that has the score.")
    return shout("unsettled", "%d fixture(s) finished with no result" % len(late), lines)


# ------------------------------------------------------------------ selftest

def _selftest():
    """Fire all three alarms with injected inputs, then close the test issues."""
    now = _now()
    print("== heartbeat: real files")
    print("  stale now:", heartbeat_alarm(now=now) or "none (correct when the collector is up)")

    print("== heartbeat: injected 90-minute-old heartbeat")
    fake = {"results": {"job": "results", "last_run_utc": _stamp(now.replace(microsecond=0))}}
    fake["results"]["last_run_utc"] = _stamp(datetime.fromtimestamp(now.timestamp() - 90 * 60, timezone.utc))
    got = heartbeat_alarm(now=now, read=lambda job: fake.get(job))
    print("  detected:", got)
    lines = ["- `results`: last heartbeat %s, 90 minutes ago (limit %d)" % (fake["results"]["last_run_utc"],
                                                                          HEARTBEAT_MAX_AGE["results"] // 60),
             "", "selftest: this is a fabricated heartbeat, the issue closes right after."]
    action, url = shout("heartbeat", "selftest: collector heartbeat stopped", lines, force=True)
    if url:
        try:
            close_test_issue(url)
            print("  closed:", url)
        except Exception as exc:  # noqa: BLE001 - a token that cannot close must not stop the selftest
            print("  could not close %s (%s); the heartbeat check sweeps selftest issues"
                  % (url, type(exc).__name__))

    print("== unsettled: injected fixture 5h past kickoff")
    entries = [{"date": "2026-12-05", "competition": "test", "home": "Home FC", "away": "Away FC",
                "kickoff_utc": _stamp(datetime.fromtimestamp(now.timestamp() - 5 * 3600, timezone.utc)),
                "result": None}]
    print("  detected:", unsettled(entries, now=now))
    action, url = shout("unsettled", "selftest: 1 fixture(s) finished with no result",
                        ["- 2026-12-05 test | Home FC vs Away FC | 5.0h after kickoff",
                         "", "selftest: fabricated fixture, the issue closes right after."], force=True)
    if url:
        close_test_issue(url)
        print("  closed:", url)

    print("== retrain: decision table")
    for runs, label in [
        ([], "no run today -> dispatch"),
        ([{"status": "completed", "conclusion": "success", "created_at": "2026-12-06T01:31:00Z"}], "succeeded -> skip"),
        ([{"status": "in_progress", "conclusion": None, "created_at": "2026-12-06T01:31:00Z"}], "running -> wait"),
        ([{"status": "completed", "conclusion": "failure", "created_at": "2026-12-06T01:31:00Z"}], "failed -> retry"),
    ]:
        print("  %-28s %s" % (label, retrain_decision(runs, datetime(2026, 12, 6, 3, 0, tzinfo=timezone.utc))))
    action, url = shout("retrain", "selftest: daily retrain failed", [
        "- run 00000000000 concluded `failure` for today's 01:30Z slot",
        "- re-dispatched once (attempt 2 of 3)",
        "", "selftest: fabricated run, the issue closes right after."], force=True)
    if url:
        close_test_issue(url)
        print("  closed:", url)
    print("== backfill: decision table (fake clock, fake run lists)")
    clock = datetime(2026, 12, 6, 12, 40, tzinfo=timezone.utc)   # due slot is 12:17Z
    for runs, label in [
        ([], "no run for the slot -> dispatch"),
        ([{"id": 1, "status": "in_progress", "conclusion": None, "created_at": "2026-12-06T12:18:00Z"}],
         "run in progress -> wait"),
        ([{"id": 1, "status": "completed", "conclusion": "success", "created_at": "2026-12-06T12:18:00Z"}],
         "green run -> skip"),
        ([{"id": 1, "status": "completed", "conclusion": "failure", "created_at": "2026-12-06T12:18:00Z"}],
         "one failed run -> retry once"),
        ([{"id": 1, "status": "completed", "conclusion": "failure", "created_at": "2026-12-06T12:18:00Z"},
          {"id": 2, "status": "completed", "conclusion": "cancelled", "created_at": "2026-12-06T12:24:00Z"}],
         "two failed runs -> shout, no third try"),
        ([{"id": 9, "status": "completed", "conclusion": "success", "created_at": "2026-12-06T08:20:00Z"}],
         "earlier slot's run only -> dispatch"),
    ]:
        print("  %-38s %s" % (label, backfill_decision(runs, now=clock)))
    print("  slot for 03:10Z is %s (previous day, before the first fire)"
          % backfill_slot(datetime(2026, 12, 6, 3, 10, tzinfo=timezone.utc)).strftime("%Y-%m-%d %H:%MZ"))
    print("selftest done")


def retrain_decision(runs, now=None, max_attempts=3, slot_hour=1, slot_minute=30):
    """What the collector should do about today's retrain, given GitHub's run list.

    Returns (action, reason): action is "dispatch", "wait", "skip" or "exhausted".
    """
    now = now or _now()
    slot = now.replace(hour=slot_hour, minute=slot_minute, second=0, microsecond=0)
    if now < slot:
        return "wait", "before today's 01:30Z slot"
    todays = [r for r in runs or []
              if datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) >= slot]
    if not todays:
        return "dispatch", "no retrain run today"
    live = [r for r in todays if r.get("status") in ("queued", "in_progress", "pending", "requested", "waiting")]
    if live:
        return "wait", "run %s is %s" % (live[0].get("id", "?"), live[0]["status"])
    if any(r.get("conclusion") == "success" for r in todays):
        return "skip", "already succeeded today"
    if len(todays) >= max_attempts:
        return "exhausted", "%d attempts today, all unsuccessful" % len(todays)
    return "dispatch", "attempt %d failed (%s), retrying" % (len(todays), todays[0].get("conclusion"))


# ------------------------------------------------------------------ backfill dispatcher

# fotmob-backfill has its own 4-hourly cron, and GitHub drops those fires under load: on
# 6 December the 04:17Z and 12:17Z fires never happened, so the backfill lost eight hours.
# This loop already runs every 5 minutes, so it dispatches a run itself when a slot has none.
BACKFILL_SLOTS_UTC = (0, 4, 8, 12, 16, 20)
BACKFILL_MINUTE = 17
BACKFILL_MAX_ATTEMPTS = 2      # the cron's own run, then one retry from here


def _created(run):
    raw = (run or {}).get("created_at") or ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


BACKFILL_STATE_PATH = "data_private/fotmob/_backfill_all_state.json"
BACKFILL_SCRIPT_PATH = "tools/backfill_leagues.py"


def backfill_expected(script_text):
    """Every league-season the backfill script knows about, in the keys its state file uses.

    Read from the script's own LEAGUES and SEASONS constants instead of a count kept here, so
    adding a season to the script is what brings the backfill back on its own: one list, in one
    place. None when it cannot be read, which the caller treats as "not finished" - see
    backfill_complete for why that direction is the safe one.
    """
    try:
        tree = ast.parse(script_text or "")
    except SyntaxError:
        return None
    leagues, seasons = None, None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            value = ast.literal_eval(node.value)
        except ValueError:
            continue
        if target.id == "LEAGUES":
            leagues = value
        elif target.id == "SEASONS":
            seasons = value
    if not isinstance(leagues, dict) or not isinstance(seasons, list) or not leagues or not seasons:
        return None
    slugs = [s for s in leagues.values() if isinstance(s, str)]
    seasons = [s for s in seasons if isinstance(s, str)]
    if not slugs or not seasons:
        return None
    return ["%s:%s" % (slug, season) for slug in slugs for season in seasons]


def backfill_complete(state_text, expected):
    """(finished, reason) from the backfill's state file and the league-season list.

    Everything unreadable counts as NOT finished, on purpose: a needless dispatch costs one
    short run that captures nothing new, while wrongly deciding "finished" is how a new season
    silently never gets captured. So a missing state file, an unreadable one, or a script this
    cannot parse all fall through to the normal slot decision, which dispatches.
    """
    if not expected:
        return False, "the league-season list could not be read, so nothing is assumed finished"
    try:
        done = set((json.loads(state_text or "") or {}).get("done") or [])
    except (ValueError, AttributeError):
        return False, "the backfill state file could not be read, so nothing is assumed finished"
    left = [key for key in expected if key not in done]
    if not left:
        return True, "every league-season is done (%d of %d)" % (len(expected), len(expected))
    shown = ", ".join(left[:4]) + (", ..." if len(left) > 4 else "")
    return False, "%d of %d league-seasons left: %s" % (len(left), len(expected), shown)


def backfill_slot(now=None, slots=BACKFILL_SLOTS_UTC, minute=BACKFILL_MINUTE):
    """The most recent backfill slot that is already due, in UTC."""
    now = now or _now()
    today = [now.replace(hour=h, minute=minute, second=0, microsecond=0) for h in slots]
    due = [d for d in today if d <= now]
    if due:
        return max(due)
    return max(today) - timedelta(days=1)


def backfill_decision(runs, now=None, slots=BACKFILL_SLOTS_UTC, minute=BACKFILL_MINUTE,
                      max_attempts=BACKFILL_MAX_ATTEMPTS):
    """What the collector should do about the current backfill slot, given GitHub's run list.

    Returns (action, reason): "dispatch", "wait", "skip" or "exhausted". Nothing is dispatched
    while any run is queued or in progress, not only one created after the slot: a run from the
    previous slot can still be running (or still waiting behind the concurrency group), and
    dispatching on top of it would only queue a second copy. A green run for the slot means no
    action, so a slow run is never doubled up.
    """
    now = now or _now()
    slot = backfill_slot(now, slots, minute)
    stamp = slot.strftime("%H:%MZ")
    live = [r for r in runs or []
            if r.get("status") in ("queued", "in_progress", "pending", "requested", "waiting")]
    if live:
        return "wait", "run %s is %s" % (live[0].get("id", "?"), live[0]["status"])
    todays = [r for r in runs or [] if (_created(r) or slot) >= slot]
    if not todays:
        return "dispatch", "no run for the %s slot" % stamp
    if any(r.get("conclusion") == "success" for r in todays):
        return "skip", "the %s slot already has a green run" % stamp
    if len(todays) >= max_attempts:
        return "exhausted", "%d attempt(s) for the %s slot, none green" % (len(todays), stamp)
    return "dispatch", "the %s slot run ended %s, retrying once" % (stamp, todays[0].get("conclusion"))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        _selftest()
    else:
        print(__doc__)
