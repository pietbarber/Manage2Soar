from datetime import timedelta

from billing.obligations import send_obligation_reminders
from siteconfig.timezone_utils import get_club_today
from utils.management.commands.base_cronjob import BaseCronJobCommand


class Command(BaseCronJobCommand):
    help = "Send reminders for club obligations that are coming due or overdue"
    job_name = "send_obligation_reminders"
    max_execution_time = timedelta(
        minutes=15
    )  # Matches K8s CronJob activeDeadlineSeconds=900

    def execute_job(self, *args, **options):
        dry_run = options.get("dry_run", False)
        summary = send_obligation_reminders(today=get_club_today(), dry_run=dry_run)

        if summary["obligation_count"] == 0:
            self.log_info("No club obligation reminders due today")
            return

        prefix = "[DRY RUN] " if dry_run else ""
        self.log_info(
            f"{prefix}Obligations reminded={summary['obligation_count']}, "
            f"notifications={summary['notification_count']}, "
            f"emails_sent={summary['email_count']}, "
            f"skipped_no_recipients={summary['skipped_no_recipients']}"
        )
