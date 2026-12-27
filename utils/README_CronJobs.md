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
Most scheduled commands inherit from `BaseCronJobCommand` (`send_duty_preop_emails` and `send_maintenance_digest` are plain `BaseCommand`s, not built on it), which provides:
- ✅ Distributed locking mechanism
- ✅ Structured logging with emojis
- ✅ Dry-run support for testing
- ✅ Database failure handling
- ✅ Performance timing
- ✅ Graceful shutdown handling

## Scheduled Commands

The schedules are defined in three places: the root `k8s-cronjobs.yaml`, the Ansible GKE template `infrastructure/ansible/roles/gke-deploy/templates/k8s-cronjobs.yml.j2`, and `m2s_scheduled_jobs` in `infrastructure/ansible/roles/m2s-app/defaults/main.yml` (single-host systemd timers). Unless noted otherwise, the commands below are scheduled in all three.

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
- **Note**: Plain `BaseCommand`; not built on `BaseCronJobCommand`

#### `notify_pending_sprs` (7:00 AM UTC)
- **Purpose**: Send one consolidated reminder per instructor for missing Student Progress Reports from the most recent finalized flying day that still has an instructor to remind, scanning back up to `--max-days`
- **Recipients**: Flight instructors with missing reports: an in-app notification, plus an email when the instructor has an email address. An instructor without one gets the notification alone
- **Repeat runs**: One reminder per instructor and flight date for as long as the instructor's notification for that date exists; a rerun sends nothing more. Notifications are deleted only when the `cleanup_old_notifications` command is run; it deletes those older than its `--days` (default 60), so afterwards only a run aimed at an older date (`--flight-date`, `--days-ago`, or `--max-days` above that) could remind again. `--resend` overrides the check
- **One day per run**: Without `--flight-date` or `--days-ago`, a run handles the most recent day that still has an instructor to remind and stops. If the run reminds nobody for that day because every send still owed for it failed, it goes on to the next such day in the same run, so a day whose sends keep failing does not hold older days back. A run therefore gets reminders out for at most one day; a run in which every send fails tries every day in the look-back that needs reminders. A later run tries the failing day again, and exits non-zero, only if it reaches that day: a newer day that reminds somebody ends the run there, with exit status zero if no send failed for it. A run with `--resend` never goes on to another day. A run in which a send failed exits non-zero, and a scheduler's retry of it is another run (the root `k8s-cronjobs.yaml` sets `backoffLimit: 2`), so while a send keeps failing one scheduled slot can get reminders out for more than one older day, one per run. No reminder is duplicated by this
- **Failed sends**: An email that raises an error while sending, or that the mail backend does not accept, leaves no notification for that instructor; the other instructors are still tried and the job then exits non-zero, naming the failures. A rerun retries them and does not repeat reminders already sent
- **Frequency**: Daily
- **Timeout**: 10 minutes
- **Note**: UTC-first schedule until tenant-specific timezone support exists; by default the command looks back only within its `--max-days` bound
- **Scheduled in**: root `k8s-cronjobs.yaml` only; not in the Ansible GKE template or the single-host timers

#### `expire_ad_hoc_days` (every 15 minutes; retries during club-local 11 PM)
- **Purpose**: Expire unconfirmed ad-hoc duty assignments for tomorrow at the night-before deadline
- **Target**: Ad-hoc duty slots
- **Frequency**: Every 15 minutes (the command acts during the club-local 23:00 hour, providing a retry window)
- **Timeout**: 5 minutes
- **Note**: Existing command, converted to use new framework

### Weekly Commands

#### `notify_late_sprs` (Monday 10:00 AM UTC)
- **Purpose**: Escalating notifications for overdue Student Progress Reports
- **Which reports**: Instruction flights on finalized logsheets, from 7 to `--max-days` (default 30) days old on the day of the run, with no report filed. A flight older than `--max-days` is no longer included
- **Escalation Levels** (by the flight's age on the day of the run; one message per instructor, labelled with the highest level among their reports):
  - 7-13 days: NOTICE
  - 14-20 days: REMINDER
  - 21-24 days: WARNING
  - 25-29 days: URGENT (subject prefixed `URGENT:`)
  - 30 days and older: FINAL (subject prefixed `FINAL NOTICE:`)
- **FINAL and the look-back**: With the default `--max-days 30` a flight is FINAL only on the one day it is exactly 30 days old. On the weekly Monday schedule that day is a run day only for flights flown on a Saturday; a Sunday flight is URGENT at 29 days on its last run and is never FINAL. More generally, a weekly run sees each flight at only three or four ages between 7 and 30 days, so a flight does not pass through every level: a Saturday flight is seen at 9, 16, 23 and 30 days and goes from WARNING to FINAL with no URGENT reminder, and a Tuesday flight is seen at 13, 20 and 27 days only (NOTICE, REMINDER, URGENT). These weekdays assume the run's local date is the Monday of the schedule. A larger `--max-days` keeps a report FINAL until that age
- **Recipients**: The instructor only (an in-app notification, plus an email when the instructor has an email address); nobody is CC'd
- **Repeat runs**: A run reminds every instructor who still has an overdue report, except that within 12 hours of a reminder a run does not repeat it unless the instructor's overdue reports or their levels have changed; this covers retries and reruns by hand. One weekly run never holds back the next, but a run by hand (or with `--resend`) less than 12 hours before a scheduled run holds that scheduled run's reminder back for an instructor whose reports and levels are unchanged. `--resend` overrides the hold
- **Failed sends**: An email that raises an error while sending, or that the mail backend does not accept, leaves no notification for that instructor; the other instructors are still tried and the job then exits non-zero, naming the failures. A rerun within the 12 hours retries them and does not repeat reminders already sent, unless that instructor's overdue reports or levels have changed. A run after the 12 hours, such as the next weekly run, reminds everybody again
- **Frequency**: Weekly
- **Timeout**: 20 minutes

#### `send_maintenance_digest` (Sunday 9:00 AM UTC)
- **Purpose**: Weekly maintenance status digest
- **Recipients**: Maintenance team
- **Frequency**: Weekly (Sunday)
- **Timeout**: 10 minutes
- **Note**: Plain `BaseCommand`; not built on `BaseCronJobCommand`
- **Scheduled in**: root `k8s-cronjobs.yaml` only; not in the Ansible GKE template or the single-host timers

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
