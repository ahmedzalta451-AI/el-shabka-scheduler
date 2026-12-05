"""Runs the El Shabka cron routes in-process on a fixed grid (no deployed site involved).

Imports shabka_api from the checked-out site repo and calls the same routes the deployed
site exposes, with a throwaway secret. Prints only a one-line summary per call: the
collectors handle private data and this repo's logs are public.
  python collect.py once   -> one results pass and one lab pass, then exit
  python collect.py loop N -> ping on the 5-minute grid for N seconds (lab every 15 min)
"""
import io, os, sys, time, json, secrets, contextlib

os.environ["CRON_SECRET"] = secrets.token_urlsafe(24)
sys.path.insert(0, os.getcwd())
quiet = io.StringIO()
with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
    import shabka_api
    from fastapi.testclient import TestClient
    client = TestClient(shabka_api.app)
HDR = {"Authorization": "Bearer " + os.environ["CRON_SECRET"]}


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
