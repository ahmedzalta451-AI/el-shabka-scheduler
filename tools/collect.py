"""Runs the El Shabka cron routes in-process on a fixed 5-minute grid (no deployed site involved).

Imports shabka_api from the checked-out site repo and calls the same routes the deployed
site exposes, with a throwaway secret. Prints only a one-line summary per call: the
collectors handle private data and this repo's logs are public.
  python collect.py once   -> one results pass and one lab pass, then exit
  python collect.py loop N -> ping on the 5-minute grid for N seconds (lab every 15 min)
  python collect.py backfill-dry -> today's real fotmob-backfill run list, decision printed,
                             nothing dispatched

It also runs the private lab's collectors itself (lab_run.py): that repo's Actions minutes ran
out on 10 December, and the egyptian-league store was the first thing to stop. Same reasoning as
below - this loop already runs, so it carries the work rather than dispatching it.

The same loop also dispatches the daily retrain workflow once its 01:30Z slot is due and
GitHub shows no retrain run for today, and dispatches fotmob-backfill when one of its 4-hourly
slots has no run of its own. A once-a-day cron can be dropped under load with no
retry, and this loop already runs every 5 minutes, so the retrain is driven from here.

The King's Cup page reads a snapshot of ESPN's season. Nothing refreshed it, so it sat on eleven
matches from 18 December with no upcoming fixtures at all. This loop now calls /api/cron/copa
hourly and shouts if that call stops returning 200.

Three things used to fail silently and are now alarms (see alerts.py): a collector heartbeat
that stops, a retrain that fails (it used to count as "handled today" and cost a whole day),
and a fixture that kicked off hours ago with no result.
"""
import base64, hashlib, io, os, subprocess, sys, threading, time, json, secrets, contextlib, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ["CRON_SECRET"] = secrets.token_urlsafe(24)
sys.path.insert(0, os.getcwd())
HDR = {"Authorization": "Bearer " + os.environ["CRON_SECRET"]}
_client = [None]


def site():
    """The in-process client for the site's cron routes, built on first use.

    Built here rather than at import time so this file can be imported without the site repo
    and its dependencies on the path: the tests and `backfill-dry` need only the GitHub calls.
    """
    if _client[0] is None:
        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            import shabka_api
            from fastapi.testclient import TestClient
            _client[0] = TestClient(shabka_api.app)
    return _client[0]

SCHED_REPO = "ahmedzalta451-AI/el-shabka-scheduler"
RETRAIN_WORKFLOW = "retrain.yml"
RETRAIN_SLOT_UTC = (1, 30)  # daily retrain slot, UTC
RETRAIN_CHECK_EVERY = 600  # seconds between checks inside one process
_retrain_checked = [0.0]

# صفحة الانتقالات: إعادة بناء يومية من مدخلات Transfermarkt المحفوظة + ماتشاتنا. الساعة ٠٢:١٠Z
# بعد الريترين (٠١:٣٠Z) اللي بيكتب season_matches.json اللي البناء بيقرا منه.
TRANSFER_WORKFLOW = "transfer.yml"
TRANSFER_SLOT_UTC = (2, 10)
_transfer_checked = [0.0]

# The user's slot is 19:00 Cairo. This is 17:00Z in winter and stays local across DST.
FIXTURE_REFRESH_TZ = ZoneInfo("Africa/Cairo")
FIXTURE_REFRESH_SLOT_LOCAL = (19, 0)
FIXTURE_REFRESH_WINDOW_MINUTES = 15
FIXTURE_REFRESH_MAX_ATTEMPTS = 2
_fixture_refresh_done_day = [None]
_fixture_refresh_attempt_day = [None]
_fixture_refresh_attempts = [0]

BACKFILL_REPO = "ahmedzalta451-AI/el-shabka-lab"
BACKFILL_WORKFLOW = "fotmob-backfill.yml"
BACKFILL_CHECK_EVERY = 600
_backfill_checked = [0.0]

TICK_REPO = "ahmedzalta451-AI/el-shabka-lab"
TICK_WORKFLOW = "lab-tick.yml"
TICK_CADENCE_MIN = 60          # lab-tick's own hourly schedule
TICK_CHECK_EVERY = 600
_tick_checked = [0.0]

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alerts  # noqa: E402 - lives next to this script
import lab_run  # noqa: E402 - runs the private lab's collectors while that repo has no minutes
import store_alarm  # noqa: E402 - the store-staleness alarm rides this loop


# الـ sha اللي الكوليكتور ده شغال عليه. بيتكتب في الـ heartbeat، والفحص اللي في فيرسيل
# بيقارنه بـ main: كوليكتور شغال على كود قديم حاجة لازم تتقال، مش حاجة تفضل مستخبية.
RUNNER_SHA = os.environ.get("GITHUB_SHA", "").strip()


# --------------------------------------------------------------------- reloading the site checkout
# The loop imports the site's app once and then runs for up to two and a half hours. That is how a
# fix pushed at 22:11 sat unused while the run that started at 22:00 kept writing results with the
# old matcher. Now every tick fingerprints the Python in the checkout and, when it has moved,
# re-executes the process so the next tick runs the new code.
#
# The fingerprint is over tracked *.py files, not over HEAD: the cron commits data every few
# minutes, and restarting on every result would be worse than the problem.
REEXEC_PRINT = os.environ.get("SHABKA_REEXEC_PRINT", "").strip()


def _git(*args, timeout=90):
    """Run git in the site checkout (the working directory the workflow starts us in)."""
    try:
        r = subprocess.run(["git", "-C", os.getcwd()] + list(args), capture_output=True,
                           text=True, timeout=timeout)
    except Exception:                              # noqa: BLE001 - no git, no reload
        return None
    return r


def code_fingerprint(ref="HEAD"):
    """A stable hash of the Python at a git ref (the files the process imports)."""
    r = _git("ls-tree", "-r", ref)
    if not r or r.returncode != 0:
        return None
    py = [line for line in r.stdout.splitlines() if line.split("\t")[-1].endswith(".py")]
    if not py:
        return None
    return hashlib.sha1("\n".join(py).encode("utf-8")).hexdigest()[:16]


def reload_site(remaining, quiet=False):
    """Pull a code change that landed after this process started, then re-exec so it is imported.

    Returns only when it did nothing. Only tracked *.py files count: the cron commits data every few
    minutes and restarting on every result would be worse than the problem. The pull only happens on
    a clean tree, a fingerprint already re-executed for is never retried (so a bad checkout cannot
    loop), and it waits for a lab pass to finish because exec replaces the process and a daemon
    thread killed mid-push would leave the private repo half written.
    """
    f = _git("fetch", "--quiet", "origin", "main")
    if not f or f.returncode != 0:
        return False
    here, there = code_fingerprint("HEAD"), code_fingerprint("origin/main")
    if not here or not there or here == there:
        return False
    done = os.environ.get("SHABKA_REEXEC_PRINT", "").strip() or REEXEC_PRINT
    if there == done:
        return False
    if lab_run.busy():
        if not quiet:
            print("%s lab pass still running, reloading after it" % time.strftime("%H:%M:%SZ", time.gmtime()),
                  flush=True)
        return False
    st = _git("status", "--porcelain")
    if not st or st.returncode != 0 or st.stdout.strip():
        if not quiet:
            print("%s site checkout has local changes, not reloading" % time.strftime("%H:%M:%SZ", time.gmtime()),
                  flush=True)
        return False
    pr = _git("pull", "--rebase", "--quiet", "origin", "main")
    if not pr or pr.returncode != 0:
        if not quiet:
            print("%s site pull failed: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                               ((pr.stderr if pr else "") or "")[:200].replace("\n", " ")), flush=True)
        return False
    print("%s reloading collector: site code %s -> %s, %ds left in this run"
          % (time.strftime("%H:%M:%SZ", time.gmtime()), here, there, max(0, int(remaining))),
          flush=True)
    os.environ["SHABKA_REEXEC_PRINT"] = there
    sys.stdout.flush()
    sys.stderr.flush()
    argv = [sys.executable, sys.argv[0], "loop", str(max(300, int(remaining)))]
    os.execv(sys.executable, argv)


def call(route):
    t = time.time()
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            r = site().get("/api/cron/" + route, headers=HDR,
                           params={"runner_sha": RUNNER_SHA} if RUNNER_SHA else None)
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {}
        bits = {"ok": body.get("ok"), "changed": body.get("changed"), "heartbeat": body.get("heartbeat"),
                "kind": body.get("kind"), "slot": body.get("slot")}
        # تغطية التشكيلات: نسبة الماتشات اللي معاها تشكيل قبل صافرة البداية، عشان الفوات تبان رقم
        # في اللوج بدل ما تفضل جوّه الملفات ومحدش شايفها
        cov = ((body.get("lineups") or {}).get("log") or {}).get("coverage") or {}
        if cov.get("fixtures"):
            bits["lineups"] = "%d/%d pre-kickoff" % (cov.get("pre_ok", 0), cov["fixtures"])
            if cov.get("missed"):
                bits["missed"] = len(cov["missed"])
        commit = body.get("commit")
        extra = " commit=" + commit[:7] if isinstance(commit, str) else ""
        print("%s %s http=%s t=%.1fs %s%s" % (time.strftime("%H:%M:%SZ", time.gmtime()), route, r.status_code,
              time.time() - t, json.dumps({k: v for k, v in bits.items() if v is not None}), extra), flush=True)
        return r.status_code
    except Exception as exc:  # noqa: BLE001
        print("%s %s failed: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()), route, type(exc).__name__), flush=True)
        return 0


def gh(path, method="GET", body=None):
    """One GitHub API call with the commit token. Raises on failure; callers decide."""
    token = os.environ.get("GH_COMMIT_TOKEN") or ""
    if not token:
        raise RuntimeError("GH_COMMIT_TOKEN is not set")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + token,
                                          "Accept": "application/vnd.github+json",
                                          "User-Agent": "el-shabka-collector"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


# كأس الملك: الصفحة كانت بتقرا لقطة اتكتبت مرة واحدة في ١٨ ديسمبر ومحدش جدّدها، فقعدت ١٠ أيام
# واقفة على ١١ ماتش ومحدش لاحظ. بقى ليها نداء كل ساعة، والفشل بيفتح إنذار مش بيسكت في اللوج.
COPA_CHECK_EVERY = 3600
_copa_checked = [0.0]

LAB_FT_SLOTS_UTC = (4, 10, 16, 22)   # ٦ ساعات بين كل بناء للتيتشر تيبل
_lab_ft_called = [0.0]


def maybe_lab_feature_table():
    """جدول الفيتشرز كل ٦ ساعات من هنا، مش من وركفلو اللاب.

    وركفلو اللاب في ريبو خاص، وActions فيه واقفة من ١٠ ديسمبر: كل تشغيل بيفشل بـ٠ خطوة وبدون لوج،
    فمفيش بناء بيوصل. البورت في الموقع هو اللي بيبني دلوقتي، واللوب ده شغال كل ٥ دقايق، فبننده على
    /api/cron/lab-feature-table في ميعاد ٠٤/١٠/١٦/٢٢Z. البناء بيمسك الجدول لو مفيش جديد، فنداء زيادة
    مش مشكلة، وحد أدنى ٥ ساعات بين النداءين يمنع التكرار.
    """
    now = time.time()
    if now - _lab_ft_called[0] < 5 * 3600:
        return
    g = time.gmtime()
    if g.tm_hour not in LAB_FT_SLOTS_UTC or g.tm_min >= 15:
        return
    _lab_ft_called[0] = now
    call("lab-feature-table")


def maybe_copa():
    """نداء كأس الملك كل ساعة: نتايج وماتشات مجدولة، والكتابة في ريبو الموقع."""
    now = time.time()
    if now - _copa_checked[0] < COPA_CHECK_EVERY:
        return
    _copa_checked[0] = now
    code = call("copa")
    if code == 200:
        # الإنذار بيتقفل لما الحالة تروح، وإلا بيفضل مفتوح للأبد والناس تتعلم تتجاهله.
        try:
            alerts.clear_alarm("copa", lambda t: "King's Cup feed is failing" in t)
        except Exception as exc:  # noqa: BLE001 - التنضيف مايوقعش الكوليكتور
            print("%s could not clear the copa alarm: %s"
                  % (time.strftime("%H:%M:%SZ", time.gmtime()), type(exc).__name__), flush=True)
        return
    msg = "%s copa call returned http=%s" % (time.strftime("%H:%M:%SZ", time.gmtime()), code)
    print(msg, flush=True)
    try:
        alerts.shout("copa", "the King's Cup feed is failing", [
            "- " + msg,
            "- يعني ماتشات الكأس الجاية مش بتنزل، والصفحة هترجع تقف زي ما حصل من ١٨ ديسمبر",
            "- الرد الكامل في لوج التشغيل، وآخر خطأ متسجل في data/copa/meta.json"])
    except Exception as exc:  # noqa: BLE001 - الإنذار نفسه مايوقعش الكوليكتور
        print("%s could not open the alarm issue: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                         type(exc).__name__), flush=True)


def maybe_retrain():
    """Dispatch the daily retrain when its slot is due and today has no retrain run yet.

    Stateless on purpose: GitHub's own run list decides, so a fresh collector process after a
    handover cannot dispatch a second retrain, and a missed slot is picked up within minutes.

    A failed run is not "handled today": the decision comes from alerts.retrain_decision, which
    retries a failed or cancelled run up to three attempts in the day and shouts on each retry,
    and shouts again when the attempts run out.
    """
    now = time.time()
    if now - _retrain_checked[0] < RETRAIN_CHECK_EVERY:
        return
    _retrain_checked[0] = now
    utc = datetime.now(timezone.utc)
    slot = utc.replace(hour=RETRAIN_SLOT_UTC[0], minute=RETRAIN_SLOT_UTC[1], second=0, microsecond=0)
    if utc < slot:
        return
    runs = gh("/repos/%s/actions/workflows/%s/runs?per_page=20" % (SCHED_REPO, RETRAIN_WORKFLOW))
    action, reason = alerts.retrain_decision(
        runs.get("workflow_runs") or [], now=utc,
        slot_hour=RETRAIN_SLOT_UTC[0], slot_minute=RETRAIN_SLOT_UTC[1])
    stamp = time.strftime("%H:%M:%SZ", time.gmtime())
    if action == "dispatch":
        gh("/repos/%s/actions/workflows/%s/dispatches" % (SCHED_REPO, RETRAIN_WORKFLOW), "POST", {"ref": "main"})
        print("%s dispatched retrain for today's %02d:%02dZ slot (%s)"
              % (stamp, RETRAIN_SLOT_UTC[0], RETRAIN_SLOT_UTC[1], reason), flush=True)
        if reason.startswith("attempt"):
            alerts.shout("retrain", "daily retrain failed and was dispatched again", [
                "- %s" % reason,
                "- re-dispatched from the collector loop; at most three attempts a day"])
        return
    if action == "exhausted":
        print("%s retrain %s" % (stamp, reason), flush=True)
        alerts.shout("retrain", "daily retrain failed on every attempt today", [
            "- %s" % reason,
            "- today's model was not retrained and the collector will not try again today"])
        return
    print("%s retrain %s: %s" % (stamp, action, reason), flush=True)


def maybe_transfer():
    """Dispatch the daily transfer rebuild once its 02:10Z slot is due and today has no run.

    نفس منطق الريترين: القرار من قائمة تشغيلات GitHub نفسها، فاللوب بيعيد المحاولة لو الجدولة
    ضاعت، ومش بيبعت أكتر من كذا محاولة في اليوم. البناء بيقرا data/players/tm_snapshot.json
    (لقطة مدخلات Transfermarkt) بدل الداتابيز، فمش محتاج أي جهاز فيه ~/pd/tm.duckdb.
    """
    now = time.time()
    if now - _transfer_checked[0] < RETRAIN_CHECK_EVERY:
        return
    _transfer_checked[0] = now
    utc = datetime.now(timezone.utc)
    slot = utc.replace(hour=TRANSFER_SLOT_UTC[0], minute=TRANSFER_SLOT_UTC[1], second=0, microsecond=0)
    if utc < slot:
        return
    runs = gh("/repos/%s/actions/workflows/%s/runs?per_page=20" % (SCHED_REPO, TRANSFER_WORKFLOW))
    action, reason = alerts.retrain_decision(
        runs.get("workflow_runs") or [], now=utc,
        slot_hour=TRANSFER_SLOT_UTC[0], slot_minute=TRANSFER_SLOT_UTC[1])
    stamp = time.strftime("%H:%M:%SZ", time.gmtime())
    if action == "dispatch":
        gh("/repos/%s/actions/workflows/%s/dispatches" % (SCHED_REPO, TRANSFER_WORKFLOW), "POST", {"ref": "main"})
        print("%s dispatched transfer rebuild for today's %02d:%02dZ slot (%s)"
              % (stamp, TRANSFER_SLOT_UTC[0], TRANSFER_SLOT_UTC[1], reason), flush=True)
        return
    print("%s transfer %s: %s" % (stamp, action, reason), flush=True)


def fixture_refresh_due(now=None, last_run_day=None):
    """Whether the 19:00 Cairo fixture refresh is due in its 15-minute window."""
    instant = now or datetime.now(timezone.utc)
    local = instant.astimezone(FIXTURE_REFRESH_TZ)
    slot = local.replace(hour=FIXTURE_REFRESH_SLOT_LOCAL[0], minute=FIXTURE_REFRESH_SLOT_LOCAL[1],
                         second=0, microsecond=0)
    return (local.date() != last_run_day and slot <= local <
            slot + timedelta(minutes=FIXTURE_REFRESH_WINDOW_MINUTES))


def _fixture_log(message):
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%SZ")
    print("%s fixture refresh: %s" % (stamp, message), flush=True)


def _fixture_sync_main():
    """Sync a clean site checkout to main without discarding anything but our own stale record commit."""
    status = _git("status", "--porcelain")
    if not status or status.returncode != 0:
        _fixture_log("could not read site checkout status")
        return None
    if status.stdout.strip():
        _fixture_log("site checkout is dirty; skipped")
        return None
    branch = _git("branch", "--show-current")
    if not branch or branch.returncode != 0 or branch.stdout.strip() != "main":
        _fixture_log("site checkout is not on main; skipped")
        return None
    fetched = _git("fetch", "--quiet", "origin", "main")
    if not fetched or fetched.returncode != 0:
        _fixture_log("could not fetch site main")
        return None
    head = _git("rev-parse", "HEAD")
    remote = _git("rev-parse", "origin/main")
    if not head or head.returncode != 0 or not remote or remote.returncode != 0:
        _fixture_log("could not resolve site main")
        return None
    local_sha, remote_sha = head.stdout.strip(), remote.stdout.strip()
    if local_sha != remote_sha:
        local_is_ancestor = _git("merge-base", "--is-ancestor", "HEAD", "origin/main")
        if local_is_ancestor and local_is_ancestor.returncode == 0:
            pulled = _git("pull", "--ff-only", "--quiet", "origin", "main")
            if not pulled or pulled.returncode != 0:
                _fixture_log("could not fast-forward site main")
                return None
        else:
            base = _git("merge-base", "HEAD", "origin/main")
            if not base or base.returncode != 0:
                _fixture_log("site main diverged; skipped")
                return None
            base_sha = base.stdout.strip()
            ahead = _git("rev-list", "--count", "%s..HEAD" % base_sha)
            changed = _git("diff", "--name-only", base_sha, "HEAD")
            if (not ahead or ahead.returncode != 0 or ahead.stdout.strip() != "1" or
                    not changed or changed.returncode != 0 or
                    changed.stdout.splitlines() != ["data/record.json"]):
                _fixture_log("site checkout has unexpected local commits; skipped")
                return None
            reset = _git("reset", "--hard", "origin/main")
            if not reset or reset.returncode != 0:
                _fixture_log("could not replace an unpushed fixture refresh with latest site main")
                return None
            _fixture_log("discarded one unpushed record-only attempt and synced latest site main")
    status = _git("status", "--porcelain")
    if not status or status.returncode != 0 or status.stdout.strip():
        _fixture_log("site checkout was not clean after sync; skipped")
        return None
    head = _git("rev-parse", "HEAD")
    return head.stdout.strip() if head and head.returncode == 0 else None


def _fixture_run_builder():
    try:
        result = subprocess.run([sys.executable, "scripts/record_fixtures.py", "--write"],
                                cwd=os.getcwd(), capture_output=True, text=True, timeout=180)
    except Exception as exc:  # noqa: BLE001
        _fixture_log("builder failed: %s" % type(exc).__name__)
        return False
    if result.returncode != 0:
        _fixture_log("builder failed (exit %d)" % result.returncode)
        return False
    summary = next((line.strip() for line in (result.stdout or "").splitlines() if line.strip()), "")
    if summary:
        _fixture_log(summary[:220])
    return True


def _fixture_commit_record():
    """Commit only the fixture builder's record.json change; return SHA, None for no diff, or False."""
    status = _git("status", "--porcelain")
    if not status or status.returncode != 0:
        _fixture_log("could not inspect builder changes")
        return False
    paths = [line[3:].strip() for line in status.stdout.splitlines()]
    if paths and paths != ["data/record.json"]:
        _fixture_log("builder touched unexpected paths; skipped commit")
        return False
    diff = _git("diff", "--quiet", "--", "data/record.json")
    if not diff:
        _fixture_log("could not inspect record diff")
        return False
    if diff.returncode == 0:
        return None
    if diff.returncode != 1:
        _fixture_log("record diff check failed")
        return False
    for key, value in (("user.name", "El Shabka"),
                       ("user.email", "268108245+ahmedzalta451-AI@users.noreply.github.com")):
        configured = _git("config", key, value)
        if not configured or configured.returncode != 0:
            _fixture_log("could not set local commit identity")
            return False
    added = _git("add", "--", "data/record.json")
    staged = _git("diff", "--cached", "--name-only")
    if (not added or added.returncode != 0 or not staged or staged.returncode != 0 or
            staged.stdout.splitlines() != ["data/record.json"]):
        _fixture_log("staging was not limited to data/record.json")
        return False
    committed = _git("commit", "--quiet", "-m", "Record upcoming fixtures and predictions")
    if not committed or committed.returncode != 0:
        _fixture_log("could not commit the fixture record")
        return False
    sha = _git("rev-parse", "HEAD")
    if not sha or sha.returncode != 0:
        _fixture_log("could not resolve fixture commit")
        return False
    return sha.stdout.strip()


def _fixture_is_on_remote():
    return _git("merge-base", "--is-ancestor", "HEAD", "origin/main")


def _fixture_push_with_retry(base_sha, commit_sha):
    pushed = _git("push", "origin", "HEAD:main")
    if pushed and pushed.returncode == 0:
        _fixture_log("pushed record-only commit %s" % commit_sha[:7])
        return True
    _fixture_log("push did not land; fetching latest main before one safe retry")
    fetched = _git("fetch", "--quiet", "origin", "main")
    if not fetched or fetched.returncode != 0:
        _fixture_log("could not fetch after push failure")
        return False
    remote = _git("rev-parse", "origin/main")
    if not remote or remote.returncode != 0:
        _fixture_log("could not resolve main after push failure")
        return False
    remote_sha = remote.stdout.strip()
    if remote_sha == commit_sha:
        return True
    already = _fixture_is_on_remote()
    if already and already.returncode == 0:
        return True
    base_on_remote = _git("merge-base", "--is-ancestor", base_sha, "origin/main")
    if not base_on_remote or base_on_remote.returncode != 0:
        _fixture_log("main changed non-fast-forward; left it untouched")
        return False
    status = _git("status", "--porcelain")
    ahead = _git("rev-list", "--count", "%s..HEAD" % base_sha)
    changed = _git("diff", "--name-only", base_sha, "HEAD")
    if (not status or status.returncode != 0 or status.stdout.strip() or
            not ahead or ahead.returncode != 0 or ahead.stdout.strip() != "1" or
            not changed or changed.returncode != 0 or
            changed.stdout.splitlines() != ["data/record.json"]):
        _fixture_log("local changes were not a single record-only commit; left them untouched")
        return False
    reset = _git("reset", "--hard", "origin/main")
    if not reset or reset.returncode != 0:
        _fixture_log("could not sync the retry to latest main")
        return False
    _fixture_log("rebuilding against latest record to preserve concurrent results")
    if not _fixture_run_builder():
        return False
    retry_commit = _fixture_commit_record()
    if retry_commit is False:
        return False
    if retry_commit is None:
        _fixture_log("latest main already contains every eligible fixture")
        return True
    retry = _git("push", "origin", "HEAD:main")
    if retry and retry.returncode == 0:
        _fixture_log("retry pushed record-only commit %s" % retry_commit[:7])
        return True
    fetched = _git("fetch", "--quiet", "origin", "main")
    already = _fixture_is_on_remote() if fetched and fetched.returncode == 0 else None
    if already and already.returncode == 0:
        return True
    _fixture_log("push failed after the bounded data-safe retry")
    return False


def refresh_fixtures():
    """Run the append-only fixture builder and publish only record.json on site main."""
    base_sha = _fixture_sync_main()
    if not base_sha:
        return False
    if not _fixture_run_builder():
        return False
    commit_sha = _fixture_commit_record()
    if commit_sha is False:
        return False
    if commit_sha is None:
        _fixture_log("no record change; nothing to push")
        return True
    return _fixture_push_with_retry(base_sha, commit_sha)


def maybe_refresh_fixtures(now=None):
    """Run the daily fixture catch-up at 19:00 Cairo, capped at two attempts."""
    instant = now or datetime.now(timezone.utc)
    local_day = instant.astimezone(FIXTURE_REFRESH_TZ).date()
    if local_day != _fixture_refresh_attempt_day[0]:
        _fixture_refresh_attempt_day[0] = local_day
        _fixture_refresh_attempts[0] = 0
    if not fixture_refresh_due(instant, _fixture_refresh_done_day[0]):
        return None
    if _fixture_refresh_attempts[0] >= FIXTURE_REFRESH_MAX_ATTEMPTS:
        return None
    _fixture_refresh_attempts[0] += 1
    try:
        ok = refresh_fixtures()
    except Exception as exc:  # noqa: BLE001 - a fixture failure must not stop the collector
        _fixture_log("check failed: %s" % type(exc).__name__)
        ok = False
    if ok or _fixture_refresh_attempts[0] >= FIXTURE_REFRESH_MAX_ATTEMPTS:
        _fixture_refresh_done_day[0] = local_day
    return ok


def gh_file(path):
    """A text file from the lab repo's main, or None when it is not there or not readable."""
    try:
        d = gh("/repos/%s/contents/%s?ref=main" % (BACKFILL_REPO, path))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    raw = (d or {}).get("content") or ""
    try:
        return base64.b64decode(raw).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def tick_decision(runs, now=None, cadence_min=TICK_CADENCE_MIN):
    """Whether lab-tick needs a dispatch: only when its newest run is older than its cadence.

    Stateless on purpose, like the backfill dispatcher: GitHub's own run list is the memory, so a
    fresh process after a handover cannot dispatch a second tick for the same hour. A queued or
    running tick counts as fresh. An unreadable list counts as due, because one extra tick costs a
    short run that dispatches nothing, while a missed one costs an hour of no collection at all.
    """
    utc = now or datetime.now(timezone.utc)
    if runs is None:
        return "dispatch", "the run list could not be read"
    newest = None
    for r in runs:
        try:
            t = datetime.strptime(r.get("created_at") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if newest is None or t > newest:
            newest = t
    if newest is None:
        return "dispatch", "no run of its own has ever been recorded"
    age = (utc - newest).total_seconds() / 60.0
    if age >= cadence_min:
        return "dispatch", "newest run is %.0f minutes old, cadence is %d" % (age, cadence_min)
    return "wait", "newest run is %.0f minutes old" % age


def maybe_tick(now=None, dry_run=False):
    """Dispatch lab-tick, the one schedule in the lab repo that has to land.

    GitHub's own crons on that repo arrive hours late (a 02:25Z slot ran at 13:25Z, and the
    workflows added on the morning of 8 Dec never ran at their first slot), so the collectors
    cannot depend on them. This loop already runs every five minutes, so it keeps the tick moving:
    the tick then dispatches whichever collector is due, from its own cadence table.
    """
    utc = now or datetime.now(timezone.utc)
    try:
        runs = gh("/repos/%s/actions/workflows/%s/runs?per_page=5" % (TICK_REPO, TICK_WORKFLOW)).get("workflow_runs") or []
    except Exception:  # noqa: BLE001 - unreadable is treated as due, see tick_decision
        runs = None
    action, reason = tick_decision(runs, now=utc)
    stamp = time.strftime("%H:%M:%SZ", time.gmtime())
    if action != "dispatch":
        print("%s tick: %s" % (stamp, reason), flush=True)
        return
    if dry_run:
        print("%s dry run: would dispatch lab-tick (%s)" % (stamp, reason), flush=True)
        return
    gh("/repos/%s/actions/workflows/%s/dispatches" % (TICK_REPO, TICK_WORKFLOW), "POST", {"ref": "main"})
    print("%s dispatched lab-tick (%s)" % (stamp, reason), flush=True)


def maybe_backfill(now=None, dry_run=False):
    """Dispatch fotmob-backfill when the current slot has no run of its own.

    That workflow has a 4-hourly cron, and GitHub drops those fires under load: on 6 December
    the 04:17Z and 12:17Z fires never happened, which is eight hours of no capture. This loop
    already runs every 5 minutes, so it covers the slot itself. Stateless on purpose: GitHub's
    own run list decides, so a fresh process after a handover cannot dispatch a second run for
    the same slot, and a run that is queued or in progress is left alone.

    The gate in front of that: while the backfill's own state file says every league-season the
    script knows about is done, this does nothing at all and says so. The workflow's cron is off
    for exactly that reason, so the dispatcher is what brings the backfill back when a new
    league-season appears in tools/backfill_leagues.py - and anything unreadable counts as "not
    finished", so a missing or broken state file dispatches instead of going quiet forever.

    `now` and `dry_run` exist for the tests and for `python collect.py backfill-dry`: a fake
    clock makes the decision table checkable, and a dry run reads the real state and run list
    while only printing what it would do. Returns the decision it acted on (or None when the
    ten-minute cache skipped this check).
    """
    utc = now or datetime.now(timezone.utc)
    if utc.timestamp() - _backfill_checked[0] < BACKFILL_CHECK_EVERY:
        return None
    _backfill_checked[0] = utc.timestamp()
    stamp = utc.strftime("%H:%M:%SZ")
    expected = alerts.backfill_expected(gh_file(alerts.BACKFILL_SCRIPT_PATH) or "")
    finished, why = alerts.backfill_complete(gh_file(alerts.BACKFILL_STATE_PATH), expected)
    if finished:
        print("%s backfill complete: %s, nothing dispatched" % (stamp, why), flush=True)
        return "complete"
    runs = gh("/repos/%s/actions/workflows/%s/runs?per_page=20" % (BACKFILL_REPO, BACKFILL_WORKFLOW))
    action, reason = alerts.backfill_decision(runs.get("workflow_runs") or [], now=utc)
    if action == "dispatch":
        if dry_run:
            print("%s dry run: would dispatch fotmob-backfill (%s; %s)" % (stamp, reason, why), flush=True)
            return action
        gh("/repos/%s/actions/workflows/%s/dispatches" % (BACKFILL_REPO, BACKFILL_WORKFLOW),
           "POST", {"ref": "main"})
        print("%s dispatched fotmob-backfill (%s; %s)" % (stamp, reason, why), flush=True)
        return action
    if action == "exhausted":
        print("%s backfill %s (%s)" % (stamp, reason, why), flush=True)
        if dry_run:
            print("%s dry run: would shout through alerts.shout" % stamp, flush=True)
            return action
        alerts.shout("backfill", "fotmob-backfill has no green run for this slot", [
            "- %s" % reason,
            "- %s" % why,
            "- the 4-hourly capture is not running and the collector will not retry this slot again"])
        return action
    print("%s backfill %s: %s (%s)" % (stamp, action, reason, why), flush=True)
    return action


def record_entries():
    """The public record as the site reads it, or None when it cannot be read."""
    try:
        r = site().get("/api/record")
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("entries") or []
    except Exception as exc:  # noqa: BLE001
        print("%s record unreadable: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                            type(exc).__name__), flush=True)
        return None


def run_alarms(heartbeat=True, results=True, stores=False):
    """The checks that must never take the collector down with them."""
    if heartbeat:
        try:
            alerts.check_heartbeats()
        except Exception as exc:  # noqa: BLE001
            print("%s heartbeat alarm failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                         type(exc).__name__, str(exc)[:120]), flush=True)
    if results:
        entries = record_entries()
        if entries is not None:
            try:
                alerts.check_unsettled(entries)
            except Exception as exc:  # noqa: BLE001
                print("%s results alarm failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                           type(exc).__name__, str(exc)[:120]), flush=True)
    if stores:
        # A store that stops being written is the failure the private repo's store-health workflow
        # used to catch, and that workflow cannot run any more (the repo has no Actions minutes, so
        # every run there starts zero steps). The judgement lives in the lab repo's store_health.py;
        # store_alarm.py asks the same question from here, where the loop is already awake. It also
        # judges freshness (newest table row against our own record, and the source's Last-Modified),
        # because a store can keep a fresh run stamp while its data has stopped growing.
        try:
            store_alarm.check(fetch_source=True)
        except Exception as exc:  # noqa: BLE001
            print("%s store alarm failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                     type(exc).__name__, str(exc)[:120]), flush=True)



BUDGET_GRACE = 600  # سماح بعد ميزانية اللوب، قبل الخروج الصلب


def start_budget_watchdog(budget, grace=BUDGET_GRACE):
    """يخرج بالعملية لما الميزانية تخلص، حتى لو فيه نداء شبكة متعلّق أو thread مش بيخلص.

    اللوب لوحده مش كفاية: أي نداء بيتعلّق بيستهلك الوقت بره الحساب، والجوب كان بيقعد
    ٥ ساعات على ميزانية ٢.٥ ساعة. الحارس ده بيمسك الحالة دي ويقفل الران في وقته.
    """
    deadline = time.monotonic() + budget + grace

    def _run():
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                print("%s budget %ds + %ds grace elapsed, exiting hard"
                      % (time.strftime("%H:%M:%SZ", time.gmtime()), budget, grace), flush=True)
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(0)
            time.sleep(min(30, max(1, left)))

    threading.Thread(target=_run, name="budget-watchdog", daemon=True).start()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = argv[0] if argv else "once"
    if mode == "tick-dry":
        print("%s tick dry run against %s, dispatch suppressed"
              % (time.strftime("%H:%M:%SZ", time.gmtime()), TICK_WORKFLOW), flush=True)
        maybe_tick(dry_run=True)
        return 0
    if mode == "backfill-dry":
        # today's real run list, the real decision, nothing dispatched: prints what the dispatcher
        # would do right now. Never touches the site, so it runs from any checkout.
        print("%s backfill dry run against %s, dispatch suppressed"
              % (time.strftime("%H:%M:%SZ", time.gmtime()), BACKFILL_WORKFLOW), flush=True)
        maybe_backfill(dry_run=True)
        return 0
    # the heartbeat check runs before the first call: the first call rewrites the heartbeat, and a
    # gap would be invisible after that
    run_alarms(heartbeat=True, results=False)
    if mode == "once":
        a = call("results")
        b = call("lab")
        run_alarms(heartbeat=False, results=True, stores=True)
        return 0 if a == 200 and b == 200 else 1
    budget = int(argv[1])
    end = time.time() + budget
    start_budget_watchdog(budget)
    reload_site(end - time.time(), quiet=True)
    while True:
        now = time.time()
        if now >= end:
            break
        nxt = (int(now) // 300 + 1) * 300
        if nxt >= end:
            break
        time.sleep(nxt - now)
        reload_site(end - time.time())
        call("results")
        # المعمل بعد نداء الموقع، وعلى ثريد: الشبكة دي هي اللي الموقع متعايش عليها، ومفيش حاجة
        # في المعمل تستاهل تأخرها. الاستثناء هنا متمسوك برضه لو الثريد نفسه اترفض يبدأ.
        try:
            lab_run.maybe_lab()
        except Exception as exc:  # noqa: BLE001
            print("%s lab pass failed to start: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                           type(exc).__name__, str(exc)[:120]), flush=True)
        if time.gmtime().tm_min % 15 < 5:
            call("lab")
        try:
            maybe_lab_feature_table()
        except Exception as exc:  # noqa: BLE001
            print("%s lab feature table call failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                                type(exc).__name__, str(exc)[:120]), flush=True)
        if time.gmtime().tm_min % 30 < 5:
            run_alarms(stores=True)
        try:
            maybe_transfer()
        except Exception as exc:  # noqa: BLE001
            print("%s transfer check failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                        type(exc).__name__, str(exc)[:120]), flush=True)
        try:
            maybe_copa()
        except Exception as exc:  # noqa: BLE001 - a failed cup refresh must not stop the collector
            print("%s copa check failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                    type(exc).__name__, str(exc)[:120]), flush=True)
        try:
            maybe_retrain()
        except Exception as exc:  # noqa: BLE001
            msg = "%s retrain check failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                       type(exc).__name__, str(exc)[:120])
            print(msg, flush=True)
            # الخطأ ده كان بيتبعت في اللوج وخلاص. لو الفحص نفسه بيفشل، مفيش ريترين بيتبعت ومحدش
            # بيعرف، وده نفس النوع اللي قعد الصبح مستخبي: حاجة بتفشل وبتفضل ساكتة.
            try:
                alerts.shout("retrain", "the retrain check itself is failing", [
                    "- " + msg,
                    "- يعني الريترين اليومي مش اتبعت، أو حالته مش مقروءة من جيتهاب",
                    "- الإنذار ده هيفضل يتكرر لحد ما نداء جيتهاب ينجح"])
            except Exception as shout_exc:  # noqa: BLE001 - الإنذار نفسه مايوقعش الكوليكتور
                print("%s could not open the alarm issue: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                                 type(shout_exc).__name__), flush=True)
        try:
            maybe_refresh_fixtures()
        except Exception as exc:  # noqa: BLE001 - a late fixture pass must not stop the collector
            print("%s fixture refresh check failed: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                            type(exc).__name__), flush=True)
        if now - _tick_checked[0] >= TICK_CHECK_EVERY:
            _tick_checked[0] = now
            try:
                maybe_tick()
            except Exception as exc:  # noqa: BLE001 - a failed tick check must not stop the loop
                print("%s tick check failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                        type(exc).__name__, str(exc)[:120]), flush=True)
        try:
            maybe_backfill()
        except Exception as exc:  # noqa: BLE001
            msg = "%s backfill check failed: %s: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                        type(exc).__name__, str(exc)[:120])
            print(msg, flush=True)
            # same reasoning as the retrain check above: a check that keeps failing silently means
            # nothing is watching the backfill at all, which is how 6 December's lost fires went unseen
            try:
                alerts.shout("backfill", "the backfill check itself is failing", [
                    "- " + msg,
                    "- يعني مفيش حاجة بتتابع الـbackfill، والـslots الضايعة مش هتتعوّض"])
            except Exception as shout_exc:  # noqa: BLE001
                print("%s could not open the alarm issue: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()),
                                                                 type(shout_exc).__name__), flush=True)


if __name__ == "__main__":
    sys.exit(main())
