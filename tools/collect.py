"""Runs the El Shabka cron routes in-process on a fixed grid (no deployed site involved).

Imports shabka_api from the checked-out site repo and calls the same routes the deployed
site exposes, with a throwaway secret. Prints only a one-line summary per call: the
collectors handle private data and this repo's logs are public.
  python collect.py once   -> one results pass and one lab pass, then exit
  python collect.py loop N -> ping on the 5-minute grid for N seconds (lab every 15 min)

The same loop also dispatches the daily retrain workflow once its 01:30Z slot is due and
GitHub shows no retrain run for today. A once-a-day cron can be dropped under load with no
retry, and this loop already runs every 5 minutes, so the retrain is driven from here.
"""
import io, os, sys, time, json, secrets, contextlib, urllib.request
from datetime import datetime, timezone

os.environ["CRON_SECRET"] = secrets.token_urlsafe(24)
sys.path.insert(0, os.getcwd())
quiet = io.StringIO()
with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
    import shabka_api
    from fastapi.testclient import TestClient
    client = TestClient(shabka_api.app)
HDR = {"Authorization": "Bearer " + os.environ["CRON_SECRET"]}

SCHED_REPO = "ahmedzalta451-AI/el-shabka-scheduler"
RETRAIN_WORKFLOW = "retrain.yml"
RETRAIN_SLOT_UTC = (1, 30)  # daily retrain slot, UTC
RETRAIN_CHECK_EVERY = 600  # seconds between checks inside one process
_retrain_checked = [0.0]


def call(route):
    t = time.time()
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            r = client.get("/api/cron/" + route, headers=HDR)
        try:
            body = r.json()
        except Exception:  # noqa: BLE001
            body = {}
        bits = {"ok": body.get("ok"), "changed": body.get("changed"), "heartbeat": body.get("heartbeat"),
                "kind": body.get("kind"), "slot": body.get("slot")}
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


def maybe_retrain():
    """Dispatch the daily retrain when its slot is due and today has no retrain run yet.

    Stateless on purpose: GitHub's own run list decides, so a fresh collector process after a
    handover cannot dispatch a second retrain, and a missed slot is picked up within minutes.
    """
    now = time.time()
    if now - _retrain_checked[0] < RETRAIN_CHECK_EVERY:
        return
    _retrain_checked[0] = now
    utc = datetime.now(timezone.utc)
    slot = utc.replace(hour=RETRAIN_SLOT_UTC[0], minute=RETRAIN_SLOT_UTC[1], second=0, microsecond=0)
    if utc < slot:
        return
    runs = gh("/repos/%s/actions/workflows/%s/runs?per_page=5" % (SCHED_REPO, RETRAIN_WORKFLOW))
    newest = (runs.get("workflow_runs") or [None])[0]
    if newest:
        created = datetime.fromisoformat(newest["created_at"].replace("Z", "+00:00"))
        if created >= slot:
            print("%s retrain already handled today: run %s %s/%s (%s)"
                  % (time.strftime("%H:%M:%SZ", time.gmtime()), newest["id"], newest["status"],
                     newest.get("conclusion"), newest["event"]), flush=True)
            return
        if newest["status"] in ("queued", "in_progress", "pending", "requested", "waiting"):
            print("%s retrain %s is %s, not dispatching"
                  % (time.strftime("%H:%M:%SZ", time.gmtime()), newest["id"], newest["status"]), flush=True)
            return
    gh("/repos/%s/actions/workflows/%s/dispatches" % (SCHED_REPO, RETRAIN_WORKFLOW), "POST", {"ref": "main"})
    print("%s dispatched retrain for today's %02d:%02dZ slot"
          % (time.strftime("%H:%M:%SZ", time.gmtime()), RETRAIN_SLOT_UTC[0], RETRAIN_SLOT_UTC[1]), flush=True)


mode = sys.argv[1] if len(sys.argv) > 1 else "once"
if mode == "once":
    a = call("results")
    b = call("lab")
    sys.exit(0 if a == 200 and b == 200 else 1)
end = time.time() + int(sys.argv[2])
while True:
    now = time.time()
    nxt = (int(now) // 300 + 1) * 300
    if nxt >= end:
        break
    time.sleep(nxt - now)
    call("results")
    if time.gmtime().tm_min % 15 < 5:
        call("lab")
    try:
        maybe_retrain()
    except Exception as exc:  # noqa: BLE001
        print("%s retrain check failed: %s: %s"
              % (time.strftime("%H:%M:%SZ", time.gmtime()), type(exc).__name__, str(exc)[:120]), flush=True)
