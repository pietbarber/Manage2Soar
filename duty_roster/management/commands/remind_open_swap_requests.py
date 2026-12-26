"""Cron command that sends reminder e-mails for open duty swap requests.

Built on ``BaseCronJobCommand``. The work is done by
``duty_roster.views_swap.send_periodic_open_swap_reminder_notifications``,
called with the club's current date and the ``--dry-run`` flag; this command
logs the outcome.
"""

from datetime import timedelta

from duty_roster.views_swap import send_periodic_open_swap_reminder_notifications
from siteconfig.timezone_utils import get_club_today
from utils.management.commands.base_cronjob import BaseCronJobCommand


class Command(BaseCronJobCommand):
    help = "Send periodic reminder emails for open duty swap requests"
    job_name = "remind_open_swap_requests"
    max_execution_time = timedelta(
        minutes=15
    )  # Matches K8s CronJob activeDeadlineSeconds=900

    def execute_job(self, *args, **options):
        dry_run = options.get("dry_run", False)
        today = get_club_today()

        summary = send_periodic_open_swap_reminder_notifications(
            today=today,
            dry_run=dry_run,
        )

        if summary["candidate_count"] == 0:
            self.log_info("No open swap requests matched reminder offsets today")
            return

        prefix = "[DRY RUN] " if dry_run else ""
        self.log_info(
            f"{prefix}Reminder candidates={summary['candidate_count']}, "
            f"requests_processed={summary['request_count']}, "
            f"emails_sent={summary['email_count']}, "
            f"skipped_no_recipients={summary['skipped_no_recipients']}"
        )
