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

A second judgement rides the same check: freshness. Every store stamp can be fresh while the data
behind it has stopped growing, because the source it reads has stopped publishing. That is what
happened on 18 December: the feature table's own run stamp was minutes old while its newest match
was the 17th, because football-data.co.uk's five league files had not been rewritten since the 14th.
So freshness is judged on dates, not on run stamps: the newest date in the table against the newest
date the source itself has published, plus the source's own Last-Modified stamp. Comparing against
our own record would fire whenever the source is simply behind, which is the source alarm's job.

  python tools/store_alarm.py check                 -> judge every store, record the verdict
  python tools/store_alarm.py check --dry-run       -> judge, print, write nothing
  python tools/store_alarm.py check --simulate egyptian_league=9
                                                    -> pretend that store is 9 hours old
"""
import email.utils
import json
import os
import sys
import urllib.request
from datetime import datetime, time, timedelta, timezone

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

# A heartbeat that falls behind the file it describes is its own kind of silence: the store keeps
# growing while its marker says it stopped (or the marker moves while nothing is written), and both
# read as healthy from different angles. Six hours is the ceiling because every job here writes at
# most a few hours apart; a wider gap is a broken marker, not a quiet source.
# (store, the heartbeat file and key that should track it)
HEARTBEAT_PAIRS = [
    ("team_summary", ["data_private/heartbeat/lab_summary.json", "last_run_utc"]),
    ("egyptian_league", ["data_private/heartbeat/lab_egypt.json", "last_run_utc"]),
    ("apifootball", ["data_private/heartbeat/apifootball.json", "last_run_utc"]),
    ("feature_table", ["data_private/heartbeat/lab_feature.json", "last_run_utc"]),
]
HEARTBEAT_LAG_H = 6

STATE_PATH = "data_private/heartbeat/store_alarm.json"
# ثابت من غير أي عدد جوّاه: العنوان هو مفتاح منع التكرار في alerts.shout، ولو فيه عدد
# كل تشغيلة كانت هتفتح issue جديد.
STORE_ALARM_TITLE = "a store stopped being written"
# a store that is already stale gets its record refreshed this often, so the file keeps a current age
REFRESH_MINUTES = 60

# ---- freshness -------------------------------------------------------------------------------
# The table that feeds the model, the public record it is judged against, and the source whose own
# stamp explains a stall. A gap over the limit is an alarm even when every store stamp is fresh.
FRESH_TABLE_META = "data_private/heartbeat/feature_table.meta.json"
FRESH_RECORD = os.path.join(os.environ.get("SHABKA_SITE_DIR") or ".", "data", "record.json")
# The table is rebuilt every six hours and the source writes its results the same evening, so a
# table that is a whole day behind what the source already published has missed a rebuild: that
# is the silent failure this half of the alarm exists for. Same-day is never a gap (both are dates).
FRESH_GAP_H = 24
SOURCE_URL = "https://www.football-data.co.uk/mmz4281/2627/%s.csv"
SOURCE_LEAGUES = ("E0", "SP1", "I1", "D1", "F1")
# Five files are five separate publications, so each league is judged on its own: a league that
# published says nothing about one that did not, and judging them together let a stale file hide
# behind a fresh one. The record names the competition in Arabic; the code is the file it lives in.
SOURCE_LEAGUE_RECORD = (
    ("E0", "الدوري الإنجليزي"),
    ("SP1", "الدوري الإسباني"),
    ("I1", "الدوري الإيطالي"),
    ("D1", "الدوري الألماني"),
    ("F1", "الدوري الفرنسي"),
)
# the source's Last-Modified is a network read: keep it, do not ask on every half-hour pass
SOURCE_RECHECK_H = 6
# The five leagues the source publishes, by the label our own record gives them. The source files
# are per-league CSVs, so the calendar that decides whether a rewrite is owed comes from the same
# five competitions.
FIVE_LEAGUES = ("الدوري الإنجليزي", "الدوري الإسباني", "الدوري الإيطالي", "الدوري الألماني",
                "الدوري الفرنسي")
# A rewrite is owed once a matchday has finished: the source writes results the same evening, so
# 24h after the last finished match the files should carry it. During a break no rewrite is owed,
# and an alarm that keeps firing through a break teaches people to ignore it: if the five leagues
# have no match in the next fortnight the source's age is not judged at all.
OWED_AFTER_H = 24
QUIET_IF_NO_MATCH_DAYS = 14
# its own title, so this alarm neither merges with a stopped store nor hides behind one
STALE_DATA_TITLE = "a store's data went stale"


def iso(dt):
    """A full UTC stamp. lab_run.stamp() prints the time only, which is fine in a log and useless
    in a record that has to survive the night."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(value):
    """A UTC instant from a full stamp, or the UTC midnight of a date-only value.

    A naive value is UTC, not local time: astimezone() on a naive datetime assumes the machine's
    timezone, so a date-only "2026-12-10" read on a Cairo machine came back as 2026-12-09T22:00Z
    and every day-level comparison was off by one. The collector runs in UTC, which hid it.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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


def heartbeat_lag(now, read=None):
    """Stores whose heartbeat and whose own file stamp disagree by more than the limit.

    Judged on the two stamps only: `now` plays no part, because the question is whether the marker
    and the data describe the same run, not whether either of them is recent (that is `judge`).
    """
    read = read or lab_run.read_value
    store_spec = {name: spec for name, spec, _limit, _note in STORES}
    rows = []
    for store, beat_spec in HEARTBEAT_PAIRS:
        beat = parse(read(beat_spec))
        data = parse(read(store_spec.get(store)))
        if beat is None or data is None:
            continue
        lag = (data - beat).total_seconds() / 3600
        rows.append({"store": "heartbeat:" + store,
                     "last": beat.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "file": data.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "age_h": round(lag, 1), "lag_h": round(lag, 1), "limit_h": HEARTBEAT_LAG_H,
                     "stale": lag > HEARTBEAT_LAG_H,
                     "note": "heartbeat is behind the file it describes"})
    return rows


def _previous():
    raw = lab_run.read_file(STATE_PATH)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def day(value):
    """A calendar day from '2026-12-18' or from a full stamp; None when it cannot be read."""
    text = str(value or "").strip()[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _read_local(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def _newest_finished(raw):
    """The newest match day in our public record that already carries a final score."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return None
    best = None
    for entry in data.get("entries") or []:
        if not (entry.get("result") or {}).get("res"):
            continue
        when = day(entry.get("date"))
        if when and (best is None or when > best):
            best = when
    return best


def _table_newest(read=None):
    read = read or lab_run.read_file
    try:
        meta = json.loads(read(FRESH_TABLE_META) or "{}")
    except ValueError:
        return None, None
    return day(meta.get("newest_record")), meta.get("rows")


def source_last_moved(now=None, opener=None):
    """The newest Last-Modified across the five league result files, or None if unreachable.

    A cache-buster is on the URL because the same host answers a cached copy to a plain repeat
    request; the stamp we want is the origin's, not an edge's.
    """
    now = now or datetime.now(timezone.utc)
    opener = opener or urllib.request.urlopen
    best = None
    for league in SOURCE_LEAGUES:
        url = (SOURCE_URL % league) + "?cb=%d" % int(now.timestamp())
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; el-shabka-lab)"})
            with opener(request, timeout=20) as response:
                stamp = response.headers.get("Last-Modified")
        except Exception:  # noqa: BLE001 - an unreachable source is not a verdict on the data
            continue
        if not stamp:
            continue
        try:
            moved = email.utils.parsedate_to_datetime(stamp).astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        if best is None or moved > best:
            best = moved
    return best


def source_newest_day(now=None, opener=None):
    """The newest match date the five league files actually publish, or None if unreachable.

    The table is judged against this, not against our own record: the record moves with ESPN and can
    know a result a day before football-data writes it, and an alarm that fires on that gap is noise.
    What we care about is our build falling behind what the source has already published.
    """
    now = now or datetime.now(timezone.utc)
    opener = opener or urllib.request.urlopen
    best = None
    for league in SOURCE_LEAGUES:
        url = (SOURCE_URL % league) + "?cb=%d" % int(now.timestamp())
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; el-shabka-lab)"})
            with opener(request, timeout=20) as response:
                raw = response.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - an unreachable source is not a verdict on the data
            continue
        for line in reversed(raw.splitlines()):
            cells = line.split(",")
            if len(cells) < 2:
                continue
            try:
                when = datetime.strptime(cells[1].strip(), "%d/%m/%Y").date()
            except ValueError:
                continue
            if best is None or when > best:
                best = when
            break
    return best


def _five_league_calendar(raw, now):
    """(آخر يوم ماتش خلص، أقرب يوم ماتش جاي) في الدوريات الخمسة، من سجلنا العام.

    التاريخ بس: السجل بيحمل competition بالعربي، والفلتر على الدوريات الخمسة اللي المصدر بينشرها.
    لو السجل مفيهوش أي صف بيهم (سجل قديم أو تسمية اتغيرت) بنحكم على كل الصفوف بدل ما نسكت.
    """
    try:
        entries = json.loads(raw or "{}").get("entries") or []
    except ValueError:
        return None, None
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    picked = [e for e in entries
              if any(str(e.get("competition") or "").startswith(name) for name in FIVE_LEAGUES)]
    if not picked:
        picked = entries
    last_finished = None
    next_match = None
    for entry in picked:
        when = day(entry.get("date"))
        if not when:
            continue
        if (entry.get("result") or {}).get("res"):
            if last_finished is None or when > last_finished:
                last_finished = when
        elif when >= today:
            if next_match is None or when < next_match:
                next_match = when
    return last_finished, next_match


def source_newest_day_by_league(now=None, opener=None):
    """{league: newest match date its own file publishes}, one request per league.

    The same five files source_newest_day reads, kept apart instead of collapsed into one maximum:
    the alarm has to name the league that is missing results, not the healthiest one.
    """
    now = now or datetime.now(timezone.utc)
    opener = opener or urllib.request.urlopen
    out = {}
    for league in SOURCE_LEAGUES:
        url = (SOURCE_URL % league) + "?cb=%d" % int(now.timestamp())
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; el-shabka-lab)"})
            with opener(request, timeout=20) as response:
                raw = response.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - an unreachable source is not a verdict on the data
            continue
        for line in reversed(raw.splitlines()):
            cells = line.split(",")
            if len(cells) < 2:
                continue
            try:
                when = datetime.strptime(cells[1].strip(), "%d/%m/%Y").date()
            except ValueError:
                continue
            out[league] = when
            break
    return out


def _league_last_finished(raw):
    """{league: last settled match date in it} from our own public record.

    Rows without a competition (or an older record shape) leave the map empty, and an empty map
    only means the per-league judgement has nothing to say: the aggregate rule still runs.
    """
    try:
        entries = json.loads(raw or "{}").get("entries") or []
    except ValueError:
        return {}
    out = {}
    for code, name in SOURCE_LEAGUE_RECORD:
        for entry in entries:
            if not str(entry.get("competition") or "").startswith(name):
                continue
            if not (entry.get("result") or {}).get("res"):
                continue
            when = day(entry.get("date"))
            when = when.date() if isinstance(when, datetime) else when
            if when and (code not in out or when > out[code]):
                out[code] = when
    return out


def freshness(now=None, read=None, read_local=None, fetch=None, previous=None, fetch_newest=None,
              fetch_league=None):
    """Is the table still taking new data, and if not, has its source stopped publishing?

    Judged on dates only: the newest row in the table against the newest finished match in our own
    record, plus the source's own Last-Modified when we are allowed to ask for it. A missing record
    file leaves the comparison unjudged rather than guessed.
    """
    now = now or datetime.now(timezone.utc)
    read_local = read_local or _read_local
    table_day, rows = _table_newest(read=read)
    record_day = _newest_finished(read_local(FRESH_RECORD))

    prior = (previous or {}).get("freshness") or {}
    published = parse(prior.get("source_newest_day"))
    published_checked = parse(prior.get("source_newest_checked_at"))
    if fetch_newest and (published_checked is None or (now - published_checked) > timedelta(hours=SOURCE_RECHECK_H)):
        got = fetch_newest(now=now)
        if isinstance(got, tuple):
            got = got[0]
        if isinstance(got, datetime):
            got = got.date()
        if got:
            published, published_checked = got, now
    # published is a date when it was just fetched and a datetime when it came back from the state
    # file, and table_day is always a datetime: mixing them raised TypeError on every pass that did
    # not re-ask the source (the 6h recheck window), which is how the freshness check went silent on
    # 24 December after its 15:30 pass. Compare days, both as dates.
    published_day = published.date() if isinstance(published, datetime) else published
    gap_h = None
    if table_day and published_day:
        gap_h = round((published_day - table_day.date()).total_seconds() / 3600, 1)

    prior = (previous or {}).get("freshness") or {}
    moved = parse(prior.get("source_last_moved"))
    checked = parse(prior.get("source_checked_at"))
    if fetch and (checked is None or (now - checked) > timedelta(hours=SOURCE_RECHECK_H)):
        fetched = fetch(now=now)
        if fetched:
            moved, checked = fetched, now
    source_age_h = round((now - moved).total_seconds() / 3600, 1) if moved else None

    # Per league, the only judgement that says something: does our own record hold a settled match
    # this file has not published? File age alone cannot tell a holiday from a dead source.
    league_published = {}
    for code, value in (prior.get("source_newest_by_league") or {}).items():
        when = day(value) if isinstance(value, str) else value
        if isinstance(when, datetime):
            when = when.date()
        if when:
            league_published[code] = when
    league_checked = parse(prior.get("source_league_checked_at"))
    if fetch_league and (league_checked is None or (now - league_checked) > timedelta(hours=SOURCE_RECHECK_H)):
        got = fetch_league(now=now)
        if got:
            league_published, league_checked = got, now
    record_by_league = _league_last_finished(read_local(FRESH_RECORD))

    # Is a rewrite even owed? A fixed age limit fired straight through the 22-25 December break,
    # when the five leagues had no match at all: a number cannot tell a quiet week from a dead
    # source. The calendar can. A rewrite is owed once a matchday has finished, and none is owed
    # while the leagues are dark, so the source's age is only judged against that.
    last_finished, next_match = _five_league_calendar(read_local(FRESH_RECORD), now)
    quiet = next_match is None or (next_match - now) > timedelta(days=QUIET_IF_NO_MATCH_DAYS)
    owed = bool(last_finished) and now > last_finished + timedelta(hours=OWED_AFTER_H)
    covered = bool(moved and last_finished and moved.date() >= last_finished.date())
    calendar_note = None
    if last_finished:
        calendar_note = "last finished match %s" % last_finished.date()
        calendar_note += (", next match %s" % next_match.date()) if next_match else ", no match scheduled"
    else:
        calendar_note = "no finished match in our record"

    reasons = []
    if gap_h is not None and gap_h >= FRESH_GAP_H:
        reasons.append("the table is %.1fh behind what the source has published (newest row %s, source newest %s)"
                       % (gap_h, table_day.date(), published))
    league_gaps = []
    if league_published and not quiet:
        for code, rec_day in sorted(record_by_league.items()):
            src_day = league_published.get(code)
            if isinstance(src_day, datetime):
                src_day = src_day.date()
            if not src_day or rec_day <= src_day:
                continue
            owed_at = datetime.combine(rec_day, time(23, 59), tzinfo=timezone.utc) + timedelta(hours=OWED_AFTER_H)
            if now <= owed_at:
                continue
            league_gaps.append({"league": code, "record": rec_day.strftime("%Y-%m-%d"),
                                "source": src_day.strftime("%Y-%m-%d")})
    for gap in league_gaps:
        reasons.append("our record has a settled %s match on %s and the %s file's newest row is %s, "
                       "so a rewrite is owed %dh after that matchday"
                       % (gap["league"], gap["record"], gap["league"], gap["source"], OWED_AFTER_H))
    if not league_published and owed and not covered and moved and not quiet:
        reasons.append("football-data.co.uk has not rewritten its five league files since %s, "
                       "and a matchday finished on %s (a rewrite is owed %dh after it; %s)"
                       % (moved.strftime("%Y-%m-%dT%H:%M:%SZ"), last_finished.date(),
                          OWED_AFTER_H, calendar_note))
    return {
        "table_newest": table_day.strftime("%Y-%m-%d") if table_day else None,
        "rows": rows,
        "record_newest": record_day.strftime("%Y-%m-%d") if record_day else None,
        "source_newest_day": published.strftime("%Y-%m-%d") if published else None,
        "source_newest_checked_at": published_checked.strftime("%Y-%m-%dT%H:%M:%SZ") if published_checked else None,
        "gap_h": gap_h,
        "source_last_moved": moved.strftime("%Y-%m-%dT%H:%M:%SZ") if moved else None,
        "source_checked_at": checked.strftime("%Y-%m-%dT%H:%M:%SZ") if checked else None,
        "source_age_h": source_age_h,
        "last_finished_match": last_finished.strftime("%Y-%m-%d") if last_finished else None,
        "next_match": next_match.strftime("%Y-%m-%d") if next_match else None,
        "rewrite_owed": owed,
        "quiet_no_matches": quiet,
        "calendar_note": calendar_note,
        "source_newest_by_league": {k: v.strftime("%Y-%m-%d") for k, v in sorted(league_published.items())},
        "record_newest_by_league": {k: v.strftime("%Y-%m-%d") for k, v in sorted(record_by_league.items())},
        "source_league_checked_at": league_checked.strftime("%Y-%m-%dT%H:%M:%SZ") if league_checked else None,
        "league_gaps": league_gaps,
        "stale": bool(reasons),
        "reasons": reasons,
    }


def _should_write(previous, stale_names, now, fresh=None):
    if previous is None:
        return True
    if sorted(previous.get("stale") or []) != sorted(stale_names):
        return True
    if fresh is not None:
        before = previous.get("freshness") or {}
        if bool(before.get("stale")) != bool(fresh.get("stale")):
            return True
        if (before.get("table_newest") or None) != (fresh.get("table_newest") or None):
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
                if r.get("lag_h") is not None:
                    lines.append("- `%s`: heartbeat %s, file %s (%.1fh behind, limit %dh)"
                                 % (r["store"], r["last"], r["file"], r["lag_h"], r["limit_h"]))
                    continue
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


def _notify_freshness(fresh, previous=None):
    """Say the data stopped growing, on the same alarm path, under its own title."""
    try:
        if fresh.get("stale"):
            lines = ["The table stopped taking new data while every collector kept running:", ""]
            lines += ["- " + reason for reason in fresh["reasons"]]
            lines.append("")
            lines.append("Newest row in the table: %s. Newest finished match in our own record: %s."
                         % (fresh.get("table_newest"), fresh.get("record_newest")))
            # The public line says which of the two things actually happened. It used to name the
            # table and our own record every time, so a stalled source was reported as if our build
            # had fallen behind the record, and anyone reading the open issue looked in the wrong
            # place. The reasons already carry the numbers.
            public = ["the data stopped growing: " + "; ".join(fresh["reasons"])]
            return alerts.shout("freshness", STALE_DATA_TITLE, lines, public_lines=public)
        if (previous or {}).get("fresh_stale"):
            return alerts.clear_alarm("freshness", lambda title: title == STALE_DATA_TITLE)
        return None
    except Exception as exc:  # noqa: BLE001 - the alarm must never stop the collector
        print("freshness alarm could not be raised: %s: %s" % (type(exc).__name__, str(exc)[:120]), flush=True)
        return None


def check(now=None, read=None, write=None, simulate=None, dry_run=False, notify=True,
          fetch_source=False, fetch=None, read_local=None, fetch_newest=None, fetch_league=None):
    """Judge every store, say so in one line per stopped store, and record the verdict."""
    now = now or datetime.now(timezone.utc)
    previous = None if dry_run else _previous()
    rows = judge(now, read=read, simulate=simulate) + heartbeat_lag(now, read=read)
    stale = [r for r in rows if r["stale"]]
    fresh = freshness(now, read=read, read_local=read_local, previous=previous,
                      fetch=(fetch or source_last_moved) if (fetch or fetch_source) else None,
                      fetch_newest=(fetch_newest or source_newest_day) if (fetch_newest or fetch_source) else None,
                      fetch_league=(fetch_league or source_newest_day_by_league) if (fetch_league or fetch_source) else None)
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

    if fresh.get("stale"):
        print("%s freshness ALARM: %s" % (lab_run.stamp(now), "; ".join(fresh["reasons"])), flush=True)
    elif fresh.get("table_newest") or fresh.get("source_last_moved"):
        print("%s freshness: table %s, source newest %s, gap %s, source last moved %s (%s%s)"
              % (lab_run.stamp(now), fresh.get("table_newest") or "?",
                 fresh.get("source_newest_day") or "?",
                 "%.1fh" % fresh["gap_h"] if fresh.get("gap_h") is not None else "?",
                 fresh.get("source_last_moved") or "not asked",
                 fresh.get("calendar_note") or "calendar unknown",
                 "; no match in the next %d days, so the source's age is not judged"
                 % QUIET_IF_NO_MATCH_DAYS if fresh.get("quiet_no_matches") else ""), flush=True)

    if not dry_run:
        if _should_write(previous, [r["store"] for r in stale], now, fresh):
            names = [r["store"] for r in stale]
            same_as_before = bool(previous) and sorted(previous.get("stale") or []) == sorted(names)
            record = {
                "checked_at": iso(now),
                "state": "stale" if (stale or fresh.get("stale")) else "ok",
                "stale": names,
                "fresh_stale": bool(fresh.get("stale")),
                "first_seen": ((previous or {}).get("first_seen") if same_as_before else iso(now))
                if stale else None,
                "stores": {r["store"]: {"last": r["last"], "age_h": r["age_h"], "limit_h": r["limit_h"]}
                           for r in rows},
                "simulated": sorted(simulate or {}),
                "freshness": fresh,
            }
            message = ("store alarm: %s stopped (%s)" % (len(stale), ", ".join(r["store"] for r in stale))
                       if stale else "store alarm: every store is writing")
            (write or lab_run.put_file)(STATE_PATH, json.dumps(record, ensure_ascii=False, indent=1) + "\n",
                                        message)
        if notify:
            _notify(stale, rows)
            _notify_freshness(fresh, previous)
    return 1 if (stale or fresh.get("stale")) else 0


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
