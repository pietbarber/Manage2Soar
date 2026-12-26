"""Rebuild ``StudentProgressSnapshot`` for members with an active status.

Calls ``instructors.utils.update_student_progress_snapshot`` once for each
member whose ``membership_status`` is among those returned by
``get_active_membership_statuses``. A missing snapshot row is created. The
command takes no options of its own.
"""

# instructors/management/commands/backfill_student_progress_snapshots.py

from django.core.management.base import BaseCommand

from instructors.utils import update_student_progress_snapshot
from members.models import Member
from members.utils.membership import get_active_membership_statuses


class Command(BaseCommand):
    help = """
    Backfill StudentProgressSnapshot for all active members.

    This command iterates through every member whose membership_status
    is in the active statuses configured in siteconfig.MembershipStatus
    and rebuilds their progress snapshot.
    """

    def handle(self, *args, **options):
        # Fetch active members
        active_statuses = get_active_membership_statuses()
        members = Member.objects.filter(membership_status__in=active_statuses)
        total = members.count()
        self.stdout.write(
            self.style.NOTICE(f"Starting backfill for {total} active members...")
        )

        # Iterate and update
        for idx, member in enumerate(members, start=1):
            update_student_progress_snapshot(member)
            self.stdout.write(
                f"[{idx}/{total}] Updated snapshot for {member.full_display_name}"
            )

        self.stdout.write(
            self.style.SUCCESS(
                "Backfill complete: all StudentProgressSnapshot records updated."
            )
        )
