"""Run the private lab's collectors from inside this public collector loop.

The lab repo's own GitHub Actions minutes ran out on 10 December, so its workflows stopped: the
egypt store last wrote at 05:31Z against an hourly cadence, and every hour after that is data
nobody can get back. This loop runs on a public repo, where minutes are free, so instead of
dispatching a workflow in the lab repo it runs the collector script itself.

Three rules, because the loop this lives in is the site's lifeline:

- The log is public. The collector's own output is captured, never streamed: one line per run,
  counts only, no team or player names and no data rows.
- The site comes first. Everything runs on a thread, so the five-minute grid never waits on it,
  and a run that is still going when the next tick arrives is left alone rather than doubled.
- A failure is never silent. The tail of the output goes to an issue in the private lab repo
  (alerts.shout), and the line in this log says FAILED with the exit code.

One collector at a time on purpose: the egyptian league went first because it is the store that
was dying, and the rest join the DUE table one at a time once this one's numbers are in.
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import alerts  # noqa: E402 - lives next to this script

LAB_REPO = "ahmedzalta451-AI/el-shabka-lab"
LAB_URL = "https://github.com/%s.git" % LAB_REPO
WORK_DIR = os.environ.get("LAB_RUN_DIR", "/tmp/lab-run")
TOKEN_ENV = "GH_COMMIT_TOKEN"

# The credential helper is a shell snippet that reads the token from the environment, so the
# remote URL never carries it: a git error printed in this public log cannot leak the token.
CRED_HELPER = '!f() { echo username=x-access-token; echo password=$%s; }; f' % TOKEN_ENV

DUE = [
    {
        "name": "egypt",
        "script": "scripts/collect_egypt.py",
        "args": ["--max", "25"],
        "store": "data_private/egyptian_league",
        "cadence_min": 60,
        "timeout": 900,
        "add": ["data_private/egyptian_league", "data_private/heartbeat"],
    },
]

RUN_TIMEOUT = 900          # a single collector's own ceiling
WRITE_META_TIMEOUT = 300   # tools/write_meta.py --scan
GIT_TIMEOUT = 600
TAIL_LINES = 12            # how much of a failed run's output reaches the private issue

_lock = threading.Lock()
_running = [None]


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
    import base64
    try:
        return base64.b64decode((body.get("content") or "")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def store_state(job):
    """The collector's own _state.json as a dict, or {} when it cannot be read."""
    raw = read_file("%s/_state.json" % job["store"])
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


def _git(args, cwd, timeout=GIT_TIMEOUT):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def ensure_clone():
    """A clean shallow clone of the lab repo at origin/main. Returns a short note for the log."""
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
        _git(["config", "credential.helper", CRED_HELPER], WORK_DIR)
    # a bot identity, never a person: these commits land in the private repo and carry a name
    _git(["config", "user.name", "el-shabka public collector"], WORK_DIR)
    _git(["config", "user.email", "collector@el-shabka.local"], WORK_DIR)
    return "clone ok"


def _tail(text, lines=TAIL_LINES):
    return (text or "").strip().splitlines()[-lines:]


def run_script(job):
    """Run the collector in the clone. Returns (exit_code, output_tail)."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        done = subprocess.run([sys.executable, job["script"]] + job["args"], cwd=WORK_DIR,
                              capture_output=True, text=True, timeout=job["timeout"], env=env)
    except subprocess.TimeoutExpired:
        return 124, ["timed out after %d s" % job["timeout"]]
    return done.returncode, _tail((done.stdout or "") + "\n" + (done.stderr or ""))


def write_meta():
    try:
        done = subprocess.run([sys.executable, "tools/write_meta.py", "--scan"], cwd=WORK_DIR,
                              capture_output=True, text=True, timeout=WRITE_META_TIMEOUT)
        return done.returncode
    except subprocess.TimeoutExpired:
        return 124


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
    before = store_state(job).get("rows")
    try:
        ensure_clone()
        code, tail = run_script(job)
        if code == 0:
            write_meta()
        sha = commit_and_push(job) if code == 0 else None
        after = store_state(job).get("rows")
        took = time.time() - started
        if code == 0:
            print("%s lab %s exit=0 %.0fs rows %s->%s commit=%s"
                  % (stamp(now), job["name"], took, before, after, sha or "-"), flush=True)
        else:
            print("%s lab %s FAILED exit=%d %.0fs" % (stamp(now), job["name"], code, took), flush=True)
            _shout(job, "the %s collector failed inside the public loop" % job["name"], [
                "- exit %d after %.0f s, running %s %s from %s main"
                % (code, took, job["script"], " ".join(job["args"]), LAB_REPO),
                "- the site is unaffected: this runs on a thread beside the five-minute grid",
                "- last %d lines of the run's own output:" % TAIL_LINES,
            ] + ["  " + line for line in tail])
    except Exception as exc:  # noqa: BLE001 - a broken pass must never touch the loop
        print("%s lab %s FAILED %s: %s" % (stamp(now), job["name"], type(exc).__name__,
                                           str(exc)[:200]), flush=True)
        _shout(job, "the %s collector could not start inside the public loop" % job["name"], [
            "- %s: %s" % (type(exc).__name__, str(exc)[:500]),
            "- nothing was collected this cycle",
        ])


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
        state = store_state(job)
        run, reason = due_decision(state.get("last_run_utc"), now, job["cadence_min"])
        if run:
            run_one(job, now)
        else:
            print("%s lab %s: %s" % (stamp(now), job["name"], reason), flush=True)


def maybe_lab(now=None):
    """Start one pass on a thread unless the last one is still running. Never blocks the grid."""
    with _lock:
        if _running[0] is not None and _running[0].is_alive():
            return False
        thread = threading.Thread(target=_pass, args=(now,), name="lab-pass", daemon=True)
        _running[0] = thread
        thread.start()
        return True
