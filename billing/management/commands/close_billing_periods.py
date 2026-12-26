"""Cron entry point that closes billing periods due under the automatic policy.

Calls ``billing.periods.close_due_periods``, which closes nothing when the
site's close policy is manual. With ``--dry-run`` it only counts the periods
that would be closed. The repository-root ``k8s-cronjobs.yaml`` schedules the
job; the Ansible job lists under ``infrastructure/`` do not include it.
"""

from datetime import timedelta

from billing.periods import close_due_periods
from utils.management.commands.base_cronjob import BaseCronJobCommand


class Command(BaseCronJobCommand):
    help = "Close due billing periods under the configured automatic policy."
    job_name = "close_billing_periods"
    max_execution_time = timedelta(minutes=5)

    def execute_job(self, *args, **options):
        periods = close_due_periods(dry_run=options.get("dry_run", False))
        if options.get("dry_run"):
            self.log_info(f"Would close {len(periods)} billing period(s)")
            return
        self.log_success(f"Closed {len(periods)} billing period(s)")
