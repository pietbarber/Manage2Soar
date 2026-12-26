"""Cron command: send queued finalization summaries and split e-mails.

Works through pending and failed ``FinalizationEmailOutbox`` rows, oldest
first, and then the due ``FlightSplitEmailOutbox`` rows, up to ``--limit``
of each. It stops starting new jobs shortly before ``max_execution_time``,
and stops the finalization jobs earlier still when split e-mails are
waiting. The sending is done in ``logsheet.utils.finalization_email`` and
``logsheet.utils.split_email``.

With ``--dry-run`` it logs how many jobs of each kind it would process and
sends nothing.
"""

from datetime import timedelta
from time import monotonic

from logsheet.models import FinalizationEmailOutbox
from logsheet.utils.finalization_email import _process_finalization_email_outbox_job
from logsheet.utils.split_email import due_split_email_jobs, process_split_email_outbox
from utils.management.commands.base_cronjob import BaseCronJobCommand


class Command(BaseCronJobCommand):
    help = "Process finalization summary and flight split email outbox jobs"
    job_name = "process_finalization_email_outbox"
    max_execution_time = timedelta(minutes=10)

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Max records to process per outbox (default: 100)",
        )

    def execute_job(self, *args, **options):
        limit = options.get("limit", 100)
        # Leave time for in-flight SMTP and cleanup before the scheduler kills the job.
        deadline = monotonic() + self.max_execution_time.total_seconds() - 60
        outbox_ids = list(
            FinalizationEmailOutbox.objects.filter(
                status__in=[
                    FinalizationEmailOutbox.STATUS_PENDING,
                    FinalizationEmailOutbox.STATUS_FAILED,
                ]
            )
            .order_by("queued_at")
            .values_list("id", flat=True)[:limit]
        )

        if self.dry_run:
            split_count = due_split_email_jobs()[:limit].count()
            self.log_info(
                f"Would process up to {len(outbox_ids)} finalization and "
                f"{split_count} split email job(s)."
            )
            return

        self.log_info(f"Processing {len(outbox_ids)} finalization email outbox job(s).")

        finalization_deadline = (
            deadline - 90 if due_split_email_jobs().exists() else deadline
        )
        for outbox_id in outbox_ids:
            if monotonic() >= finalization_deadline:
                break
            _process_finalization_email_outbox_job(outbox_id)

        process_split_email_outbox(limit, deadline=deadline)
