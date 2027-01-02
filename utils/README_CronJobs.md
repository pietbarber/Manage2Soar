# Kubernetes CronJob System for Manage2Soar

## Overview
This directory contains a distributed CronJob system that runs scheduled tasks across multiple Kubernetes pods with database-level locking to prevent race conditions and duplicate execution.

## Architecture

### Distributed Locking
- **CronJobLock Model**: PostgreSQL-based locking using unique constraints
- **Pod Identification**: Each pod identified by hostname for debugging
- **Lock Expiration**: A lock expires after the command's `max_execution_time` (default 1 hour); an expired lock is replaced on the next run
- **Graceful Failures**: Commands handle database connectivity issues gracefully

### Base Command Framework
Scheduled application commands such as `send_duty_preop_emails` and `send_maintenance_digest` inherit from `BaseCronJobCommand`, which provides:
- ✅ Distributed locking mechanism
- ✅ Structured logging with emojis
- ✅ Dry-run support for testing
- ✅ Database failure handling
- ✅ Performance timing
- ✅ Graceful shutdown handling

## Scheduled Commands

The [schedule catalog](../infrastructure/ansible/scheduled-jobs.yml) supplies
the GKE CronJobs, default single-host systemd calendars, and the generated
standalone `k8s-cronjobs.yaml` manifest. Schedules use UTC across all targets.
When changing a default, update both schedule expressions in the catalog and
regenerate the standalone manifest from the repository root.

```bash
.venv/bin/python infrastructure/scripts/render-k8s-cronjobs.py > k8s-cronjobs.yaml
```

- GKE and single-host run Django's built-in `clearsessions` daily at 03:00 UTC.
  It deletes expired sessions idempotently and runs without an application lock.
  The standalone manifest retains its existing job set.
- Single-host runs the hourly `cleanup_login_attempts` through a dedicated
  systemd timer controlled by `m2s_cleanup_login_attempts_enabled`. Its calendar
  and timeout come from the same catalog.
- GKE uses deployment-prefixed names, tenant labels where applicable, and its
  configured image, secrets, and suspend flag. The standalone manifest retains
  its existing names, image, credential mounts, and cleanup retry limit.
- Both Ansible deployments now include billing close every 15 minutes, pending
  SPR notices at 07:00 daily, swap expiry at 03:10 daily, swap reminders at 03:20
  daily, and the maintenance digest on Sundays at 09:00. These schedules come
  from the previous standalone manifest.

### Daily Commands

#### `notify_aging_logsheets` (8:00 AM UTC)
- **Purpose**: Notify duty officers about logsheets 7+ days old and not finalized
- **Recipients**: Current duty officer
- **Frequency**: Daily
- **Timeout**: 15 minutes
- **Testing**: Found 1 aging logsheet in production data

#### `send_obligation_reminders` (8:00 AM UTC)
- **Purpose**: Remind officers about Club Obligations (recurring filings and payments) as each reminder date arrives, and weekly while one is overdue
- **Recipients**: The obligation's responsible member, or the treasurers when none is set (email plus an in-app notification)
- **Frequency**: Daily
- **Timeout**: 15 minutes
- **Note**: Does nothing while the billing app is disabled; see `billing/docs/obligations.md`

#### `send_duty_preop_emails` (6:00 AM UTC)
- **Purpose**: Send pre-operation emails to duty officers for next day
- **Recipients**: Tomorrow's duty officers
- **Frequency**: Daily
- **Timeout**: 10 minutes

#### `notify_pending_sprs` (7:00 AM UTC)
- **Purpose**: Send one consolidated email per instructor for missing Student Progress Reports from the most recent finalized flying day that still has an instructor to remind, scanning back up to `--max-days`, and keep every instructor's consolidated in-app SPR notice up to date. Each run also writes that notice, with no email, for an instructor who owes a report and has none linked (also after it was retired and a report became outstanding again), or who dismissed theirs and owes a report that was never in one
- **Recipients**: Flight instructors with missing reports: the one in-app SPR notice per instructor (shared with `notify_late_sprs`, listing every report they still owe), plus an email when one is due and the instructor has an email address. The notice does not depend on the email
- **Repeat runs**: One email per instructor and flight date, recorded per report in `SPRReminderObligation`; a rerun sends nothing more and updates the same notice. A report added later to a date already emailed about joins the notice without an email. `--resend` overrides the check
- **One day per run**: Without `--flight-date` or `--days-ago`, a run handles the most recent day that still has an instructor to remind and stops. If the run reminds nobody for that day because every instructor still owed a reminder for it could not be emailed (failed or refused send, invalid or held address, or an error), it goes on to the next such day in the same run, so a day whose sends keep failing does not hold older days back; a run that has stopped sending (three sends in a row failed without an SMTP reply code) does not go on. A run therefore gets reminders out for at most one day. An instructor whose send failed is not tried again on the later days of that run, so one run counts one failure against an address. A later run looks at the failing day again only if it reaches that day: a newer day that reminds somebody ends the run there, with exit status zero if no send failed for it. A run with `--resend` never goes on to another day. A run in which a send failed exits non-zero, and a scheduler's retry of it is another run (the root `k8s-cronjobs.yaml` sets `backoffLimit: 2`), so while a send keeps failing one scheduled slot can get reminders out for more than one older day, one per run. No email is duplicated by this
- **Failed sends**: An email whose send raises an SMTP or connection error (`smtplib.SMTPException`, `OSError`), or that the mail backend does not accept, is recorded and logged (instructor's primary key, error class and SMTP code, never the address); the instructor keeps the in-app notice, the other instructors are still tried and the job then exits non-zero, naming the failures and, when they all share one error class, saying so. A rerun retries them and does not repeat emails already accepted or write a second notice. After three failed attempts in a row to one address, each within 12 hours of the one before (attempts of `notify_late_sprs` count as well), this job makes no further attempt until 12 hours after the last, unless `--resend` is given; such a run exits zero and its output says how many instructors were held and why. This hold stops any further run within those 12 hours, such as a rerun by hand or the retries of a scheduler that allows more than two (with `backoffLimit: 2` the scheduled run and both retries all attempt); three failed daily runs never reach it. A failure that is not a refusal, to an address held for a refusal in the last 14 days, is not recorded and does not count towards this hold. After three sends in a row in one run fail without an SMTP reply code (no connection, a time-out, a TLS or protocol error), the run attempts no further email and exits non-zero saying how many were not attempted. An address that does not validate goes on the permanent hold at once: it is reported in the output and the log, does not make the job exit non-zero, and is not tried again until the run scheduled 7 days later unless the address changes or `--resend` is given. A recipient refused with a 5xx code is put on that hold only at the end of the run, and only if the run had an email accepted, or if its record still had the address held for a refusal no more than 14 days old when the run tried it (the attempt after the hold has ended, or `--resend`), or if it was the only address refused in the run and had already been refused at least 12 hours before (a refusal more than 14 days after the address's previous failure counts as a first one); otherwise the mail server may be at fault, nobody is held for these refusals, and the job exits non-zero saying how many recipients were refused, so the next run tries them again. Two or more refusals in a run with nothing accepted never hold anybody who was not held before. A run killed before its end holds nobody. Any other error while reminding an instructor is logged, the others are still handled, and the job exits non-zero saying how many instructors were affected. Details: `instructors/docs/notifications.md`
- **Frequency**: Daily
- **Timeout**: 10 minutes
- **Note**: UTC-first schedule until tenant-specific timezone support exists; by default the command looks back only within its `--max-days` bound

#### `expire_ad_hoc_days` (every 15 minutes; retries during club-local 11 PM)
- **Purpose**: Expire unconfirmed ad-hoc duty assignments for tomorrow at the night-before deadline
- **Target**: Ad-hoc duty slots
- **Frequency**: Every 15 minutes (the command acts during the club-local 23:00 hour, providing a retry window)
- **Timeout**: 5 minutes
- **Note**: Existing command, converted to use new framework

### Weekly Commands

#### `notify_late_sprs` (Monday 10:00 AM UTC)
- **Purpose**: Escalating notifications for overdue Student Progress Reports
- **Which reports**: Instruction flights on finalized logsheets, from 7 to `--max-days` (default 30) days old on the day of the run, with no report filed. The day of the run is the club's local date (`SiteConfiguration.club_timezone`), not the server's. A flight older than `--max-days` is no longer included
- **Escalation Levels** (by how long the report has been outstanding, counted in days from the flight to the day of the run; one message per instructor, labelled with the highest level among their reports). With the default `--max-days 30`:
  - 7-13 days: NOTICE
  - 14-20 days: REMINDER
  - 21-23 days: WARNING
  - 24-30 days: FINAL (subject prefixed `FINAL NOTICE:`)
- **FINAL and the look-back**: A report is FINAL when a run 7 days later (the interval of the weekly schedule, `SPR_REMINDER_INTERVAL_DAYS`) would no longer include it, that is in the last 7 days of the look-back, `--max-days` minus 6 up to `--max-days` (24 to 30 with the default). On the weekly schedule, with a look-back of 13 or more, every flight is therefore FINAL on exactly one run, the last one that includes it, whichever weekday it was flown on. With the Monday job and the default look-back, flights flown Saturday to Monday are reminded four times (NOTICE, REMINDER, WARNING, FINAL) and flights flown Tuesday to Friday three times (NOTICE, REMINDER, FINAL), because a weekly run sees each flight at only three or four ages. These weekdays assume the club's local date at the time of the run is the Monday of the schedule
- **URGENT**: The level from 25 days (subject prefixed `URGENT:`) applies only below the FINAL age, so it does not occur with the default look-back, where FINAL starts at 24 days. It occurs with `--max-days` of 32 or more: with `--max-days 45`, 25-38 days is URGENT and 39-45 days FINAL
- **Other look-backs and other run days**: The lower levels keep their thresholds and FINAL always covers the last 7 days, so with `--max-days` of 13 or less every reminder is FINAL, and below 13 flights from some weekdays are never 7 to `--max-days` days old on a weekly run day and get no reminder. `--max-days` below 7 is refused with an error, since no report younger than 7 days is overdue. The rule looks at ages, not at runs: a run by hand on another day, or a job scheduled more often than weekly, labels a report FINAL on every run in its last 7 days, and a report whose last weekly run is missed gets no FINAL reminder
- **Recipients**: The instructor only (the one in-app SPR notice per instructor, shared with `notify_pending_sprs`, plus an email when the instructor has an email address); nobody is CC'd. A weekly run updates the notice and does not add another; failed emails are handled as described for `notify_pending_sprs`
- **Repeat runs**: A run emails every instructor who still has an overdue report, except that it sends nothing while every one of the instructor's overdue reports was emailed at its current level within the last 12 hours; this covers retries and reruns by hand. A new overdue report or a higher level is emailed; a report completed in the meantime causes no email. One weekly run never holds back the next, but a run by hand (or with `--resend`) less than 12 hours before a scheduled run holds that scheduled run's email back for an instructor whose reports and levels are unchanged. `--resend` overrides the hold
- **Failed sends**: As for `notify_pending_sprs`, with one difference: this job applies no hold after repeated failures and attempts the email on every run unless the address is on the permanent hold (until the run scheduled 7 days later), so failures of the daily job do not cost an instructor the weekly email; its own failed attempts do count towards the daily job's hold. The notice stays, the failure is recorded, the others are still tried and the job exits non-zero for failed sends, for refused recipients that were not put on hold, for emails not attempted because the run stopped sending, and for any other error. A rerun within the 12 hours retries the failures and does not repeat the emails already accepted. A run after the 12 hours, such as the next weekly run, emails everybody again
- **Frequency**: Weekly
- **Timeout**: 20 minutes

#### `send_maintenance_digest` (Sunday 9:00 AM UTC)
- **Purpose**: Weekly maintenance status digest
- **Recipients**: Maintenance team
- **Frequency**: Weekly (Sunday)
- **Timeout**: 10 minutes

### Monthly Commands

#### `report_duty_delinquents` (1st of month 7:00 AM UTC)
- **Purpose**: Report actively flying members not performing duty obligations
- **Analysis**: Cross-correlates flight activity with duty participation
- **Recipients**: Member managers
- **Frequency**: Monthly (1st of month)
- **Timeout**: 30 minutes
- **Testing**: Found 19 delinquent members in production data
- **Parameters**:
  - `--lookback-months=12`: Flight activity window (default: 12)
  - `--min-flights=3`: Minimum flights to be considered active (default: 3)
  - `--min-membership-months=3`: Months of membership before the duty obligation begins (default: 3)

## Deployment

### Apply CronJobs
```bash
kubectl apply -f k8s-cronjobs.yaml
```

### View CronJobs
```bash
kubectl get cronjobs
kubectl describe cronjob notify-aging-logsheets
```

### View Job History
```bash
kubectl get jobs
kubectl logs job/notify-aging-logsheets-1234567890
```

### Manual Execution
```bash
kubectl create job --from=cronjob/notify-aging-logsheets manual-test-$(date +%s)
```

## Configuration

### Environment Variables
All CronJobs use the `manage2soar-env` secret which should contain:
- `DATABASE_URL`: PostgreSQL connection string
- `EMAIL_HOST_USER`: SMTP username
- `EMAIL_HOST_PASSWORD`: SMTP password
- `SECRET_KEY`: Django secret key

`GOOGLE_APPLICATION_CREDENTIALS` is not part of that secret: most jobs in the manifest set it directly to `/app/gcp-credentials.json`, a file mounted from the `gcp-sa-key` secret.

### Resources
- **Light Commands** (notifications, emails): 64Mi RAM, 50m CPU
- **Heavy Commands** (analysis, reports): 128-256Mi RAM, 100-200m CPU

### Security
- Uses Google Cloud service account for storage access
- Secrets mounted as volumes (not environment variables)
- No privileged containers
- Resource limits enforced

## Testing

### Local Testing
```bash
# Test with dry-run to avoid side effects
python manage.py notify_aging_logsheets --dry-run --verbosity=2
python manage.py notify_late_sprs --dry-run --verbosity=2
python manage.py report_duty_delinquents --dry-run --verbosity=2

# Test with actual execution (be careful!)
python manage.py notify_aging_logsheets --verbosity=2
```

### Production Validation
All commands have been tested with production data:
- ✅ Database connectivity working (34.66.12.127)
- ✅ Real data queries returning expected results
- ✅ Email/notification creation functioning
- ✅ Distributed locking preventing race conditions
- ✅ Error handling for database failures

## Monitoring

### Health Checks
- Monitor CronJob success/failure history
- Check for stuck jobs (activeDeadlineSeconds)
- Watch for lock contention in database
- Monitor resource usage

### Logging
Commands built on `BaseCronJobCommand` log the start and end of each run; the lock lines appear only with `--verbosity=2`:
```
🔒 Acquired lock for notify_aging_logsheets
🚀 Starting notify_aging_logsheets on pod <pod-id>
✅ Completed notify_aging_logsheets in 2.34s
🔓 Released lock for notify_aging_logsheets
```

### Alerts
Set up monitoring for:
- Failed CronJob executions
- Long-running jobs approaching timeout
- Database lock contention
- Email delivery failures

## Troubleshooting

### Common Issues

#### CronJob Not Starting
```bash
kubectl describe cronjob <name>
kubectl get events --field-selector involvedObject.name=<cronjob-name>
```

#### Job Failing
```bash
kubectl logs job/<job-name>
kubectl describe job <job-name>
```

#### Database Lock Issues
```bash
# Check for stale locks
python manage.py shell
>>> from utils.models import CronJobLock
>>> CronJobLock.objects.all()
```

#### Job Failed With "did not run"
A command built on `BaseCronJobCommand` exits non-zero when it could not run
the job, so that the Job is shown as failed instead of succeeded:

- `<job> did not run: its lock is held by <pod> until <time>`: another
  process holds the lock. There are three causes:
  - That pod is still running. The job is in progress and nothing needs
    doing.
  - The pod was killed (out of memory, node loss) before it could release
    the lock.
  - The previous run finished but could not delete its lock row; its
    output then has an "Error releasing lock" line.

  In the last two cases the lock stays until the time shown. The job can
  run again after that, or straight away once the stale row is deleted from
  `CronJobLock`.
- `<job> did not run: expired locks could not be cleaned up` or
  `its lock could not be acquired`: a database error.

On Kubernetes the Job is retried (`backoffLimit`) within seconds. Against a
stale lock the retries normally fail for the same reason. If the holder was
a real run that finishes in that window, for example a Job created by hand
while the scheduled one starts, the retry runs the job a second time straight
after the first. The single-host systemd timers do not retry: the unit is
marked failed and the next attempt is the next scheduled run.

#### Email Not Sending
- Check SMTP credentials in secret
- Verify email settings in Django settings
- Test with `--dry-run` to see what would be sent

### Performance
- **Aging Logsheets**: ~2-5s execution time
- **Late SPRs**: ~5-15s execution time  
- **Duty Delinquents**: ~10-30s execution time (complex analysis)

## Security Considerations
- All commands run with minimal privileges
- Secrets managed through Kubernetes secrets
- No sensitive data in logs
- Resource limits prevent resource exhaustion
- Database connections properly closed

## Future Enhancements
- Add Prometheus metrics for monitoring
- Implement Slack notifications alongside email
- Add retry policies for transient failures
- Consider using Redis for faster locking mechanism
- Add more sophisticated scheduling (e.g., skip holidays)
