# el-shabka-scheduler
Pings the El Shabka site's secret-guarded cron endpoints on a 5/15-minute grid. No data or secrets live here; the secret is a GitHub Actions secret.

## Changing a scheduled job: one step, not two

Removing the old path and starting the new one have to land as the same step, or there is a
window where neither exists. On 6 December the once-a-day retrain cron was removed in 16ee245
while the collector loop that was supposed to replace it was not yet running: the process alive
at the time had started on an earlier commit, and the queued run behind it carried 16ee245 but
had not started. Today's retrain was six hours late and nothing said so. If a replacement lives
in a process that is already running, wait until a process carrying the new code is the one that
removes the old trigger - or keep both until one of them is observed doing the job.
