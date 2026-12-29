"""Management command that deletes old notifications.

Deletes every ``Notification`` whose ``created_at`` is more than ``--days``
days ago (default 60), dismissed or not. This is separate from the
member-facing display window, ``DISPLAY_WINDOW_DAYS`` in
``notifications.models``, which hides rows without deleting them.

Built on ``BaseCronJobCommand``, which supplies the job lock and the
``--dry-run`` and ``--force`` options; with ``--dry-run`` the command
deletes no notifications and reports how many it would delete.

The counts are written to the command's output (at verbosity 1 and above).
``execute_job`` returns nothing: Django writes a command's return value to
stdout and accepts only a string there, so returning the count made any run
that found something to purge, dry run or not, fail after its work was done
(issue #1394).
"""

from datetime import timedelta

from django.db.models import Case, Count, IntegerField, When
from django.utils.timezone import now

from notifications.models import Notification
from utils.management.commands.base_cronjob import BaseCronJobCommand


class Command(BaseCronJobCommand):
    help = "Purge notifications older than 60 days to prevent accumulation of stale notifications"
    job_name = "cleanup_old_notifications"
    # Allow time for large cleanup operations
    max_execution_time = timedelta(minutes=30)

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--days",
            type=int,
            default=60,
            help="Number of days after which notifications are purged (default: 60)",
        )

    def execute_job(self, *args, **options):
        purge_days = options.get("days", 60)
        cutoff_date = now() - timedelta(days=purge_days)

        self.log_info(
            f"Looking for notifications older than {purge_days} days (before {cutoff_date.date()})"
        )

        # Find notifications older than the cutoff (both dismissed and undismissed)
        old_notifications = Notification.objects.filter(created_at__lt=cutoff_date)

        # Get stats for logging (use aggregate to avoid multiple DB queries)
        stats = old_notifications.aggregate(
            dismissed_count=Count(
                Case(When(dismissed=True, then=1), output_field=IntegerField())
            ),
            total_count=Count("id"),
        )
        notification_count = stats["total_count"]

        if notification_count == 0:
            self.log_info("No old notifications found to purge")
            return

        dismissed_count = stats["dismissed_count"]
        undismissed_count = notification_count - dismissed_count

        self.log_info(
            f"Found {notification_count} old notification(s): "
            f"{dismissed_count} dismissed, {undismissed_count} undismissed"
        )

        if not options.get("dry_run"):
            # Perform the actual deletion with error handling
            try:
                deleted_count, _ = old_notifications.delete()
                self.log_success(
                    f"Successfully purged {deleted_count} notification(s) older than {purge_days} days"
                )
            except Exception as e:
                self.log_error(f"Failed to delete notifications: {str(e)}")
                raise
        else:
            self.log_info(
                f"Would purge {notification_count} notification(s) older than {purge_days} days"
            )
