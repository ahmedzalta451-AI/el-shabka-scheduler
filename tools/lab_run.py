"""Run the private lab's collectors from inside this public collector loop.

The lab repo's own GitHub Actions minutes ran out on 10 December, so its workflows stopped: the
egypt store last wrote at 05:31Z against an hourly cadence, and every hour after that is data
nobody can get back. This loop runs on a public repo, where minutes are free, so instead of
dispatching a workflow in the lab repo it runs the collector scripts itself.

Three rules, because the loop this lives in is the site's lifeline:

- The log is public. The collector's own output is captured, never streamed: one line per run,
  counts only, no team or player names and no data rows.
- The site comes first. Everything runs on a thread, so the five-minute grid never waits on it,
  and a run that is still going when the next tick arrives is left alone rather than doubled.
- A failure is never silent. The tail of the output goes to an issue in the private lab repo
  (alerts.shout), and the line in this log says FAILED with the exit code.

Collectors are added one at a time, in the order that stops the most unrecoverable loss first,
and each one's numbers are checked before the next is added.
"""
import base64
import json
import re
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alerts  # noqa: E402 - lives next to this script

LAB_REPO = "ahmedzalta451-AI/el-shabka-lab"
SITE_REPO = "ahmedzalta451-AI/el-shabka-predictions"
LAB_URL = "https://github.com/%s.git" % LAB_REPO
WORK_DIR = os.environ.get("LAB_RUN_DIR", "/tmp/lab-run")
SELF_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_ENV = "GH_COMMIT_TOKEN"

# The credential helper is a shell snippet that reads the token from the environment, so the
# remote URL never carries it: a git error printed in this public log cannot leak the token.
CRED_HELPER = '!f() { echo username=x-access-token; echo password=$%s; }; f' % TOKEN_ENV

# One entry per collector this loop carries.
#   steps      : argv lists run in order; the first non-zero exit stops the rest
#   last       : file + key that holds this store's own last-run stamp, for the due decision
#   rows       : optional file + key holding a row count, printed as before->after
#   env        : extra environment for the steps (matches the collector's own workflow)
#   log_run    : store name for tools/log_run.py, when the workflow logged its exit that way
#   meta       : paths for tools/write_meta.py (None means --scan, False means skip)
#   timeout    : ceiling for the whole run of steps, from the collector's own workflow
DUE = [
    {
        # Absences are cleared by FotMob once a match ends, so a missed pre-match window is lost
        # for good: this is the collector whose gaps cannot be rebuilt, hence second in the list.
        "name": "fotmob",
        # الملخص بيتعاد بناؤه هنا، مع كل كابتشر، وميتاداته معاه: قبل كده كان بيتجدد من باص
        # lab_cron اللي بيتنادى على شرط سلوت مش مضمون، فكان بيفضل ورا الستور يوم كامل.
        "steps": [["scripts/collect_fotmob.py", "--max", "60"], ["scripts/team_summary.py"]],
        # TEAM_SUMMARY_* مكتوبين صريح هنا: lab_cron بيحطّهم في os.environ لبناء الملخص بتاعه
        # في ستور مؤقت ومبيرجّعهمش، فالعملية اللي بتشغّل الجوب ده بتورّثهم — ومن غير السطرين
        # دول team_summary.py بيكتب في مجلد مؤقت بره الكلون، فمفيش فرق يتكومّت والجوب يبان
        # «نجح» وهو ما عملش حاجة (حصل ٣٠ ديسمبر الساعة ١٩:٠٥Z).
        "env": {"FOTMOB_PRE_H": "24", "TEAM_SUMMARY_IN": "data_private/fotmob",
                "TEAM_SUMMARY_OUT": "data_private/team_summary.json"},
        # الملخص بيتبني هنا كل ٤ ساعات، فمين ما يبنيه هو اللي لازم يكتب هارتبيته: الماركر
        # كان بيتكتب من بورت Vercel مرة في اليوم بس، فبعد أول بناء من هنا بقى أقدم من الملف.
        "heartbeat": ["lab_summary"],
        "heartbeat_at": ["data_private/team_summary.json", "generated_at"],
        "last": ["data_private/fotmob/_runs.jsonl", "run_at"],
        "cadence_min": 240,
        "log_run": "fotmob",
        "timeout": 1500,
        "add": ["data_private/fotmob", "data_private/heartbeat", "data_private/team_summary.json"],
        "meta": ["data_private/team_summary.json"],
    },
    {
        # The private repo's own sportmonks workflow died with the minutes. Sidelined snapshots
        # survive on this source (unlike FotMob), but the pre-kickoff window is what the model
        # reads, so it runs hourly like egypt. The key comes in the environment and is written to
        # a temp file here because the script reads a key file by design; it never enters the clone.
        "name": "sportmonks",
        "steps": [
            ["-c", "import os, pathlib; p = pathlib.Path('/tmp/sm.key'); "
                   "p.write_text(os.environ['SPORTMONKS_API_KEY'].strip()); p.chmod(0o600)"],
            ["scripts/collect_sportmonks.py", "--pre-hours", "12",
             "--max-fixtures", "40", "--max-teams", "30"],
            ["-c", "import os; os.path.exists('/tmp/sm.key') and os.remove('/tmp/sm.key')"],
        ],
        "env": {"SM_KEY_FILE": "/tmp/sm.key"},
        "needs_env": "SPORTMONKS_API_KEY",
        "last": ["data_private/sportmonks/_state.json", "last_run_utc"],
        "rows": ["data_private/sportmonks/_state.json", "sidelined_snapshots"],
        "cadence_min": 60,
        "timeout": 900,
        "add": ["data_private/sportmonks", "data_private/heartbeat"],
    },
    {
        # 59 hours behind: the model has been training on a table whose newest match is 7 December.
        # Its own workflow is four commands in a row, each of which has to pass before the next.
        "name": "feature_table",
        "steps": [
            ["-c", "import shutil, os; shutil.rmtree('/tmp/lab-raw', ignore_errors=True); "
                   "os.path.exists('data_private/feature_table.csv') and "
                   "shutil.copy('data_private/feature_table.csv', '/tmp/ft_prev.csv')"],
            ["tools/build_feature_table.py", "--raw", "/tmp/lab-raw",
             "--out", "data_private/feature_table.csv", "--refresh", "--accept-history-shift"],
            [os.path.join(SELF_DIR, "ft_guard.py"), "--prev", "/tmp/ft_prev.csv",
             "--new", "data_private/feature_table.csv", "--max-drop", "0.02"],
            ["tools/assert_fresh.py", "data_private/feature_table.csv", "120", "mtime",
             "--min-lines", "40000"],
            ["scripts/team_summary.py"],
            ["tools/assert_fresh.py", "data_private/team_summary.json", "90", "generated_at",
             "--min-bytes", "100000"],
        ],
        # counts and league codes only: the size of a rebuild has to be readable from this log
        "echo": ["history shift accepted:", "rows "],
        "last": ["data_private/feature_table/_runs.jsonl", "run_at"],
        "cadence_min": 360,
        "log_run": "feature_table",
        "meta": ["data_private/feature_table.csv", "data_private/team_summary.json"],
        "timeout": 1800,
        "add": ["data_private/feature_table.csv", "data_private/team_summary.json",
                "data_private/feature_table", "data_private/heartbeat"],
    },
    # 365scores (الدوري المصري، comp 552) — **موقوف بأمر أحمد، ٢٨ ديسمبر ٧:٢١م**:
    # «متسحبش من FotMob/365Scores أي حاجة جديدة من دلوقتي، وخصوصًا اللايف».
    # آخر سحب اتنفذ ٢٨ ديسمبر ١٣:٢٨Z، والجوب كان هيشتغل تاني ٢٩ ديسمبر ١٣:٢٨Z.
    # الإيقاف تنفيذ للتعليم، مش اجتهاد. لإرجاعه: فك التعليق عن البلوك ده، أو خلي أحمد
    # يرفع الإيقاف عن المخزن المصري تحديدًا. أثر جانبي متوقع: إنذار store لـ365scores
    # بعد ٣٦ ساعة (مسجّل في ops/alerts.md)، لأن المخزن مش هيتكتب.
    # {
    #     "name": "365scores",
    #     "steps": [["scripts/collect_365.py", "--comp", "552", "--max", "40"]],
    #     "last": ["data_private/365scores/_runs.jsonl", "run_at"],
    #     "cadence_min": 1440,
    #     "log_run": "365scores",
    #     "timeout": 1500,
    #     "add": ["data_private/365scores", "data_private/heartbeat"],
    # },
    {
        # The private repo's daily backfill stopped with its minutes. Free plan: a 100-call ceiling and
        # --cap 90, so it runs once a day and its own counter stops a second pass in the same day.
        # Raw payloads stay in data_private/apifootball: the licence allows storing and training,
        # not publishing.
        "name": "apifootball",
        "steps": [["tools/apifootball_collect.py", "backfill",
                   "--from", "2022-07-01", "--to", "2025-06-30",
                   "--max-fixtures", "0", "--cap", "90",
                   "--min-interval", "6.5", "--quiet"]],
        "needs_env": "API_FOOTBALL_KEY",
        "heartbeat": True,
        "last": ["data_private/apifootball/state/calls.jsonl", "ts"],
        "cadence_min": 1440,
        "timeout": 1800,
        "add": ["data_private/apifootball", "data/apifootball", "data_private/heartbeat"],
    },
    {
        # Cup results are storage and display only: the ESPN terms we work under do not allow
        # training on their data, so nothing here reaches the feature table or the model. The
        # sweep is yesterday .. +3 days, so a late kickoff change is still caught next pass.
        "name": "copa",
        "steps": [["tools/copa_del_rey.py", "daily"]],
        "env": {"SHABKA_STORE_ROOT": WORK_DIR, "COPA_WORKERS": "4"},
        "last": ["data_private/copa/state.json", "last_run"],
        "rows": ["data_private/copa/state.json", "events"],
        "cadence_min": 30,
        "timeout": 600,
        "add": ["data_private/copa", "data/copa"],
        "mirror": ["data/copa/matches.csv"],
    },
    {
        # Not a collector: it points the store-backup ref at the current main, which is the second
        # copy we can recover from if a bad commit or a force-push rewrites the store.
        "name": "store_backup",
        "kind": "ref_backup",
        "last": ["data_private/heartbeat/store_backup.json", "run_at"],
        "cadence_min": 1440,
        "timeout": 300,
        "add": [],
    },
]

FAIL_LOG = "data_private/heartbeat/lab_failures.jsonl"
FAIL_KEEP = 5              # only the newest failures are kept; the file must stay small
STEP_TIMEOUT_SLACK = 120   # a step may use the run's ceiling plus this
GIT_TIMEOUT = 600
TAIL_LINES = 12            # how much of a failed run's output reaches the private issue

_lock = threading.Lock()
_running = [None]
_skip_reported = set()   # one skip line per process, not one every pass


def stamp(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%H:%M:%SZ")


def due_decision(last_run_utc, now, cadence_min):
    """(run?, reason) for one collector. Pure: the test pins it without a clock or a network.

    An unreadable or missing timestamp counts as due, for the same reason tick_decision does:
    one extra run costs a few minutes, a missed hour of collection cannot be recovered.
    """
    if not last_run_utc:
        return True, "no readable last run"
    try:
        last = datetime.strptime(last_run_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return True, "last run %r is not a timestamp" % (last_run_utc,)
    age = (now - last).total_seconds() / 60.0
    if age >= cadence_min:
        return True, "last run is %.0f minutes old, cadence is %d" % (age, cadence_min)
    return False, "last run is %.0f minutes old" % age


def _token():
    return os.environ.get(TOKEN_ENV) or ""


def read_file(path):
    """A text file from the lab repo's main, or None when it is missing or unreadable."""
    token = _token()
    if not token:
        return None
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/contents/%s?ref=main" % (LAB_REPO, path),
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "User-Agent": "el-shabka-collector"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    try:
        return base64.b64decode((body.get("content") or "")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def read_value(spec):
    """One value out of a store file named as [path, key]. A .jsonl file reads its last line."""
    if not spec:
        return None
    raw = read_file(spec[0])
    if not raw:
        return None
    try:
        if spec[0].endswith(".jsonl"):
            lines = [line for line in raw.splitlines() if line.strip()]
            if not lines:
                return None
            return json.loads(lines[-1]).get(spec[1])
        return json.loads(raw).get(spec[1])
    except (ValueError, AttributeError):
        return None


def _git(args, cwd, timeout=GIT_TIMEOUT):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def ensure_clone():
    """A clean shallow clone of the lab repo at origin/main. Raises with a short reason."""
    if not _token():
        raise RuntimeError("%s is not set" % TOKEN_ENV)
    if os.path.isdir(os.path.join(WORK_DIR, ".git")):
        fetched = _git(["-c", "credential.helper=" + CRED_HELPER, "fetch", "--depth", "1",
                        "origin", "main"], WORK_DIR)
        if fetched.returncode != 0:
            raise RuntimeError("fetch failed: %s" % (fetched.stderr or fetched.stdout).strip()[-300:])
        reset = _git(["reset", "--hard", "origin/main"], WORK_DIR)
        if reset.returncode != 0:
            raise RuntimeError("reset failed: %s" % (reset.stderr or reset.stdout).strip()[-300:])
    else:
        os.makedirs(os.path.dirname(WORK_DIR) or "/tmp", exist_ok=True)
        cloned = _git(["-c", "credential.helper=" + CRED_HELPER, "clone", "--depth", "1",
                       LAB_URL, WORK_DIR], os.path.dirname(WORK_DIR) or "/tmp")
        if cloned.returncode != 0:
            raise RuntimeError("clone failed: %s" % (cloned.stderr or cloned.stdout).strip()[-300:])
    # set on every pass, not only at clone time: a work dir that outlives one pass (the bridge
    # running from a laptop) had its helper cleared by hand once and every push after it failed
    _git(["config", "credential.helper", CRED_HELPER], WORK_DIR)
    # a bot identity, never a person: these commits land in the private repo and carry a name
    _git(["config", "user.name", "el-shabka public collector"], WORK_DIR)
    _git(["config", "user.email", "collector@el-shabka.local"], WORK_DIR)


SECRETS = [
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[redacted-token]"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "[redacted-token]"),
    (re.compile(r"ghs_[A-Za-z0-9]{20,}"), "[redacted-token]"),
    (re.compile(r"x-access-token:[^@\s]+@"), "x-access-token:[redacted]@"),
    (re.compile(r"https://[^/\s@]+:[^@\s]+@"), "https://[redacted]@"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{10,}"), "Bearer [redacted]"),
]


def scrub(text):
    """No token and no credential-bearing URL ever reaches the repo, even in a failure tail."""
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


def put_file(path, text, message):
    """Create or replace one file in the lab repo through the contents API."""
    token = _token()
    if not token:
        raise RuntimeError("%s is not set" % TOKEN_ENV)
    url = "https://api.github.com/repos/%s/contents/%s" % (LAB_REPO, path)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
               "User-Agent": "el-shabka-collector", "Content-Type": "application/json"}
    sha = None
    try:
        with urllib.request.urlopen(urllib.request.Request(url + "?ref=main", headers=headers),
                                    timeout=30) as r:
            sha = (json.loads(r.read().decode("utf-8", "replace")) or {}).get("sha")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    payload = {"message": message, "branch": "main",
               "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}
    if sha:
        payload["sha"] = sha
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="PUT",
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


def _api(method, path, body=None):
    token = _token()
    if not token:
        raise RuntimeError("%s is not set" % TOKEN_ENV)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + token,
                                          "Accept": "application/vnd.github+json",
                                          "User-Agent": "el-shabka-collector",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}



def mirror_to_site(path, message):
    """Copy one file from the lab clone into the site repo, only when it changed.

    The cup page reads data/copa/matches.csv from the site checkout, and the collector writes it
    here. Without this the page would keep showing whatever was bundled at the last deploy.
    Never raises: a mirror that fails must not fail the collector that produced the data.
    """
    try:
        with open(os.path.join(WORK_DIR, path), encoding="utf-8") as fh:
            text = fh.read()
        cur = _api("GET", "/repos/%s/contents/%s" % (SITE_REPO, path))
        same = False
        if cur.get("content"):
            same = base64.b64decode(cur["content"]).decode("utf-8", "replace") == text
        if same:
            return None
        body = {"message": message, "content": base64.b64encode(text.encode("utf-8")).decode(),
                "branch": "main"}
        if cur.get("sha"):
            body["sha"] = cur["sha"]
        res = _api("PUT", "/repos/%s/contents/%s" % (SITE_REPO, path), body)
        return ((res.get("commit") or {}).get("sha") or "")[:7]
    except Exception as exc:  # noqa: BLE001 - the store is already written and pushed
        print("mirror %s to the site failed: %s: %s" % (path, type(exc).__name__, str(exc)[:120]),
              flush=True)
        return None


def backup_ref():
    """Point the store-backup ref at main. Returns the sha it now holds."""
    head = _api("GET", "/repos/%s/git/ref/heads/main" % LAB_REPO) or {}
    before = (head.get("object") or {}).get("sha") or ""
    if not before:
        raise RuntimeError("main's sha could not be read")
    put_file("data_private/heartbeat/store_backup.json",
             json.dumps({"run_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "main_sha": before}, indent=1) + "\n",
             "store backup: %s" % before[:7])
    head = _api("GET", "/repos/%s/git/ref/heads/main" % LAB_REPO) or {}
    sha = (head.get("object") or {}).get("sha") or before
    try:
        _api("PATCH", "/repos/%s/git/refs/heads/store-backup" % LAB_REPO, {"sha": sha, "force": True})
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        _api("POST", "/repos/%s/git/refs" % LAB_REPO,
             {"ref": "refs/heads/store-backup", "sha": sha})
    return sha


def record_failure(job, code, tail):
    """Keep the last few failures where the private repo can be read, scrubbed and small.

    The public log gets one line by design, and the issue alarm needs a permission this token
    does not have, so without this a failure has nowhere to say why it failed.
    """
    try:
        raw = read_file(FAIL_LOG) or ""
        kept = [line for line in raw.splitlines() if line.strip()][-(FAIL_KEEP - 1):]
        entry = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "job": job["name"], "exit": code,
                 "tail": [scrub(line)[:400] for line in tail]}
        kept.append(json.dumps(entry, ensure_ascii=False))
        put_file(FAIL_LOG, "\n".join(kept) + "\n",
                 "lab failures: %s exit %d" % (job["name"], code))
    except Exception as exc:  # noqa: BLE001 - reporting a failure must not fail the pass
        print("%s lab %s could not record the failure: %s" % (stamp(), job["name"],
                                                             type(exc).__name__), flush=True)


def _tail(text, lines=TAIL_LINES):
    return (text or "").strip().splitlines()[-lines:]


def run_steps(job):
    """Run the job's steps in the clone. Returns (exit_code, output_tail)."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env.update(job.get("env") or {})
    ceiling = job["timeout"] + STEP_TIMEOUT_SLACK
    spent = 0.0
    output = ""
    for argv in job["steps"]:
        started = time.time()
        try:
            done = subprocess.run([sys.executable] + argv, cwd=WORK_DIR, capture_output=True,
                                  text=True, timeout=max(30, ceiling - spent), env=env)
        except subprocess.TimeoutExpired:
            return 124, output + "\ntimed out after %.0f s: %s" % (time.time() - started,
                                                                    " ".join(argv))
        spent += time.time() - started
        output += (done.stdout or "") + "\n" + (done.stderr or "") + "\n"
        if done.returncode != 0:
            return done.returncode, output
    return 0, output


def log_run(job, code):
    """The workflow logged each run's exit into the store's _runs.jsonl; keep that going."""
    if not job.get("log_run"):
        return
    try:
        subprocess.run([sys.executable, "tools/log_run.py", job["log_run"], str(code)], cwd=WORK_DIR,
                       capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        pass


def write_meta(job):
    meta = job.get("meta", None)
    if meta is False:
        return
    argv = ["tools/write_meta.py"] + (meta if meta else ["--scan"])
    try:
        subprocess.run([sys.executable] + argv, cwd=WORK_DIR, capture_output=True, text=True,
                       timeout=300)
    except subprocess.TimeoutExpired:
        pass


def heartbeat_names(job):
    """The heartbeat files this job owns, as a list. True means one named after the job."""
    names = job.get("heartbeat")
    if not names:
        return []
    if names is True:
        return [job["name"]]
    return [names] if isinstance(names, str) else list(names)


def write_heartbeats(job, output, code, sha=None):
    """Write this job's heartbeat into the working tree, so it rides the same commit as its data.

    Written afterwards through the contents API it landed in a second commit, seconds late, and the
    two drifted apart for good: on 31 December team_summary.json said 15:30Z while its heartbeat
    still said 30 December 15:56Z, and the check that reads them called a working job stopped.
    `heartbeat_at` lets the marker carry the artefact's own stamp instead of the wall clock.
    """
    names = heartbeat_names(job)
    if not names:
        return []
    at = None
    if job.get("heartbeat_at"):
        rel, key = job["heartbeat_at"]
        path = Path(WORK_DIR) / rel
        try:
            at = json.loads(path.read_text(encoding="utf-8")).get(key)
        except Exception:  # noqa: BLE001 - a missing stamp falls back to the clock
            at = None
    if not (isinstance(at, str) and at.endswith("Z")):
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    first = next((ln.strip() for ln in (output or "").splitlines() if ln.strip()), "")
    body = json.dumps({"job": None, "last_run_utc": at,
                       "summary": {"rows": [first] if first else [], "exit": code},
                       "runner": sha or ""}, ensure_ascii=False, indent=1) + "\n"
    written = []
    for name in names:
        path = Path(WORK_DIR) / "data_private" / "heartbeat" / ("%s.json" % name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body.replace('"job": null', '"job": "%s"' % name), encoding="utf-8")
            written.append(name)
        except OSError:
            continue
    return written


def commit_and_push(job):
    """Commit what the run wrote and push it, surviving the heartbeat race. Returns the sha."""
    staged = _git(["add", "-A"] + job["add"], WORK_DIR)
    if staged.returncode != 0:
        raise RuntimeError("git add failed: %s" % (staged.stderr or staged.stdout).strip()[-300:])
    if _git(["diff", "--cached", "--quiet"], WORK_DIR).returncode == 0:
        return None
    msg = "%s store: %s (public collector)" % (job["name"],
                                               datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
    committed = _git(["commit", "-m", msg], WORK_DIR)
    if committed.returncode != 0:
        raise RuntimeError("git commit failed: %s" % (committed.stderr or committed.stdout).strip()[-300:])
    pushed = subprocess.run(["bash", ".github/scripts/push-with-retry.sh"], cwd=WORK_DIR,
                            capture_output=True, text=True, timeout=GIT_TIMEOUT, env=os.environ.copy())
    if pushed.returncode != 0:
        raise RuntimeError("push failed: %s" % (pushed.stderr or pushed.stdout).strip()[-300:])
    return _git(["rev-parse", "--short", "HEAD"], WORK_DIR).stdout.strip()


def run_one(job, now=None):
    """One collector, end to end. Prints exactly one line; never raises."""
    started = time.time()
    before = read_value(job.get("rows"))
    try:
        if job.get("kind") == "ref_backup":
            sha = backup_ref()
            print("%s lab %s exit=0 %.0fs ref=store-backup@%s"
                  % (stamp(now), job["name"], time.time() - started, sha[:7]), flush=True)
            return
        ensure_clone()
        code, output = run_steps(job)
        tail = _tail(output)
        log_run(job, code)
        if code == 0:
            write_meta(job)
            write_heartbeats(job, output, code)
        sha = commit_and_push(job) if code == 0 else None
        if code == 0 and job.get("mirror"):
            for path in job["mirror"]:
                mirrored = mirror_to_site(path, "%s: %s" % (job["name"], os.path.basename(path)))
                if mirrored:
                    print("%s lab %s mirrored %s to the site @%s"
                          % (stamp(now), job["name"], path, mirrored), flush=True)
        after = read_value(job.get("rows"))
        took = time.time() - started
        if code == 0 and heartbeat_names(job):
            # The heartbeat is committed with the data above; this only says which markers went in.
            print("%s lab %s heartbeat=%s at=%s"
                  % (stamp(now), job["name"], ",".join(heartbeat_names(job)),
                     read_value(job.get("heartbeat_at")) or "-"), flush=True)
        if code == 0:
            # الإنذار بيتقفل لما الجوب يرجع ينجح، وإلا كل فشل بيولّد Issue مفتوح للأبد
            # والناس تتعلم تتجاهل الإنذارات (زي #20 النهاردة: فشل ١:١٢ ونجح ٦:٠٢ وفضل مفتوح).
            _clear(job)
            rows = " rows %s->%s" % (before, after) if job.get("rows") else ""
            print("%s lab %s exit=0 %.0fs%s commit=%s"
                  % (stamp(now), job["name"], took, rows, sha or "-"), flush=True)
            # a job can name the lines of its own output that are safe to repeat here: counts only
            prefixes = tuple(job.get("echo") or ())
            for line in output.splitlines():
                if prefixes and line.strip().startswith(prefixes):
                    print("%s lab %s | %s" % (stamp(now), job["name"], line.strip()[:200]), flush=True)
        else:
            print("%s lab %s FAILED exit=%d %.0fs" % (stamp(now), job["name"], code, took), flush=True)
            record_failure(job, code, tail)
            _shout(job, "the %s collector failed inside the public loop" % job["name"], [
                "- exit %d after %.0f s, running %s from %s main"
                % (code, took, " + ".join(" ".join(argv) for argv in job["steps"]), LAB_REPO),
                "- the site is unaffected: this runs on a thread beside the five-minute grid",
                "- last %d lines of the run's own output:" % TAIL_LINES,
            ] + ["  " + line for line in tail])
    except Exception as exc:  # noqa: BLE001 - a broken pass must never touch the loop
        print("%s lab %s FAILED %s: %s" % (stamp(now), job["name"], type(exc).__name__,
                                           str(exc)[:200]), flush=True)
        record_failure(job, 1, ["%s: %s" % (type(exc).__name__, str(exc))])
        _shout(job, "the %s collector could not start inside the public loop" % job["name"], [
            "- %s: %s" % (type(exc).__name__, str(exc)[:500]),
            "- nothing was collected this cycle",
        ])


def _clear(job):
    """يقفل إنذارات الجوب اللي حالتها راحت. التنضيف مايوقعش الباص."""
    name = job["name"]
    for frag in ("the %s collector failed inside the public loop" % name,
                 "the %s collector could not start inside the public loop" % name):
        try:
            alerts.clear_alarm("lab-%s" % name, lambda t, f=frag: t == f)
        except Exception as exc:  # noqa: BLE001
            print("%s lab %s could not clear its alarm: %s" % (stamp(), name,
                                                              type(exc).__name__), flush=True)


def _shout(job, title, lines):
    """Report to the private lab repo's issues. A failure to report must not fail the pass."""
    try:
        alerts.shout("lab-%s" % job["name"], title, lines)
    except Exception as exc:  # noqa: BLE001
        print("%s lab %s could not open the alarm issue: %s" % (stamp(), job["name"],
                                                               type(exc).__name__), flush=True)


def _pass(now=None):
    now = now or datetime.now(timezone.utc)
    for job in DUE:
        # A collector whose credential is not in this repo's environment would only fail every
        # pass and fill the failure log: say once per pass that it is skipped, and collect nothing.
        missing = job.get("needs_env")
        if missing and not os.environ.get(missing):
            # A missing credential is a failure, not a quiet skip: the job stops collecting and
            # nothing else says so. Record it where every other failure lands, and shout once per
            # process so the alarm issue does not fill up with the same line every pass.
            why = "%s is not set in this workflow, so %s collected nothing" % (missing, job["name"])
            print("%s lab %s FAILED: %s" % (stamp(now), job["name"], why), flush=True)
            record_failure(job, 1, [why])
            if job["name"] not in _skip_reported:
                _skip_reported.add(job["name"])
                _shout(job, "the %s collector cannot run: %s is missing" % (job["name"], missing), [
                    "- %s is not set in this environment" % missing,
                    "- nothing was collected this cycle",
                    "- fix the credential: the job stays silent until it is set",
                ])
            continue
        run, reason = due_decision(read_value(job.get("last")), now, job["cadence_min"])
        if run:
            run_one(job, now)
        else:
            print("%s lab %s: %s" % (stamp(now), job["name"], reason), flush=True)


def busy():
    """True while a lab pass is still running on its thread."""
    with _lock:
        return _running[0] is not None and _running[0].is_alive()


def maybe_lab(now=None):
    """Start one pass on a thread unless the last one is still running. Never blocks the grid."""
    with _lock:
        if _running[0] is not None and _running[0].is_alive():
            return False
        thread = threading.Thread(target=_pass, args=(now,), name="lab-pass", daemon=True)
        _running[0] = thread
        thread.start()
        return True
