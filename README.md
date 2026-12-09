# el-shabka-scheduler
Pings the El Shabka site's secret-guarded cron endpoints on a 30-minute grid. No data or secrets live here; the secret is a GitHub Actions secret.

## Changing a scheduled job: one step, not two

Removing the old path and starting the new one have to land as the same step, or there is a
window where neither exists. On 6 December the once-a-day retrain cron was removed in 16ee245
while the collector loop that was supposed to replace it was not yet running: the process alive
at the time had started on an earlier commit, and the queued run behind it carried 16ee245 but
had not started. Today's retrain was six hours late and nothing said so. If a replacement lives
in a process that is already running, wait until a process carrying the new code is the one that
removes the old trigger - or keep both until one of them is observed doing the job.

## The fotmob-backfill fallback dispatcher

`fotmob-backfill` in the lab repo used to carry its own 4-hourly cron (`17 */4 * * *`), and GitHub
drops those fires under load: on 6 December the 04:17Z and 12:17Z fires never happened, which is
eight hours of no capture. `tools/collect.py` already runs on a 30-minute grid, so it dispatches the
slot itself.

The check runs in this order:

1. **The gate.** It reads the lab repo's `data_private/fotmob/_backfill_all_state.json` and the
   `LEAGUES`/`SEASONS` constants in `tools/backfill_leagues.py`. While every league-season the
   script knows about is in the done list it prints one line and stops: no dispatch, no alarm.
   Anything it cannot read (missing state file, unreadable file, a script it cannot parse) counts
   as **not finished**, so it falls through to step 2. That direction is deliberate: a needless
   dispatch costs one short run that captures nothing new, while wrongly deciding "finished" is
   how a new season silently never gets captured.
2. **The slot decision.** `alerts.backfill_decision` reads that workflow's own run list (one call
   per check, cached ten minutes) and dispatches only when the current slot has no run at all, or
   its one run failed. A queued, running or green run means no action; two attempts for one slot
   shout once through `alerts.shout`. The workflow's concurrency group is the second line of
   defence.

That is why `fotmob-backfill.yml` has no cron any more: the backfill finished on 7 December and
the dispatcher is what brings it back, on its own, the moment a new league-season appears in the
script. Nothing needs re-enabling by hand, and `workflow_dispatch` stays for a manual run.

Proof, in this order:

    python3 -m unittest discover -s tests -v            # decision table and gate on a fake clock
    GH_COMMIT_TOKEN=... python3 tools/collect.py backfill-dry

The dry run reads today's real state file, script and run list, and prints the decision it would
act on. It never dispatches, so it is safe to run at any time.

## The lab tick dispatcher

`lab-tick` in the lab repo is the one schedule there that has to land: it reads each collector's
last run and dispatches the ones whose cadence has expired. GitHub's own crons on that repo do not
carry it — a 02:25Z slot ran at 13:25Z on 8 December, and the workflows added that morning never ran
at their first slot at all. This loop already runs every thirty minutes, so it pokes the tick when the
tick's own newest run is older than its hourly cadence (`tick_decision`, unit-tested in
`tests/test_tick_dispatch.py`). Stateless, like the backfill dispatcher: the run list is the memory,
so a handover cannot double-dispatch, and an unreadable list counts as due.

`python tools/collect.py tick-dry` prints the decision without dispatching.
