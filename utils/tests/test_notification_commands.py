"""
Test suite for the notification management commands.

Tests the actual production commands: aging logsheets, late SPRs, and duty delinquents.
These are the commands running in production Kubernetes CronJobs.
"""

import re
from datetime import time, timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from duty_roster.management.commands.notify_aging_logsheets import (
    Command as AgingLogsheetsCommand,
)
from duty_roster.management.commands.report_duty_delinquents import (
    Command as DutyDelinquentsCommand,
)
from instructors.management.commands.notify_late_sprs import Command as LateSPRsCommand
from instructors.models import InstructionReport
from logsheet.models import Airfield, Flight, Logsheet
from members.models import Member
from notifications.management.commands.cleanup_old_notifications import (
    Command as CleanupNotificationsCommand,
)
from notifications.models import Notification
from utils.models import CronJobLock

User = get_user_model()


class TestAgingLogsheetsCommand(TransactionTestCase):
    """Test the aging logsheets notification command."""

    def setUp(self):
        """Set up test data."""
        # Create test member who will act as duty officer
        self.duty_member = Member.objects.create(
            username="duty_officer",
            email="duty@test.com",
            first_name="Duty",
            last_name="Officer",
            membership_status="Full Member",
        )

        # Create aging logsheet (8 days old)
        old_date = timezone.now().date() - timedelta(days=8)
        airfield = Airfield.objects.create(identifier="KFRR", name="KFRR Field")
        self.aging_logsheet = Logsheet.objects.create(
            log_date=old_date,
            airfield=airfield,
            created_by=self.duty_member,
            finalized=False,
        )

        # Create fresh logsheet (3 days old)
        fresh_date = timezone.now().date() - timedelta(days=3)
        self.fresh_logsheet = Logsheet.objects.create(
            log_date=fresh_date,
            airfield=airfield,
            created_by=self.duty_member,
            finalized=False,
        )

        # Assign duty officer directly on the logsheet (current system)
        self.aging_logsheet.duty_officer = self.duty_member
        self.aging_logsheet.save()

        self.command = AgingLogsheetsCommand()

    def test_identifies_aging_logsheets(self):
        """Test that command identifies logsheets older than 7 days."""
        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_notification") as mock_send:
                # Execute non-dry run but patch the notifier to avoid external side-effects
                self.command.handle(dry_run=False, verbosity=1)

        # Should identify 1 aging logsheet
        mock_send.assert_called_once()
        call_args = mock_send.call_args[0]
        duty_officer, logsheet_data = call_args

        assert duty_officer == self.duty_member
        # logsheet_data is a list of (logsheet, days_old) tuples
        assert len(logsheet_data) == 1
        assert logsheet_data[0][0] == self.aging_logsheet
        assert duty_officer == self.duty_member

    def test_ignores_fresh_logsheets(self):
        """Test that fresh logsheets are not flagged."""
        # Delete the aging logsheet, only keep fresh one
        self.aging_logsheet.delete()

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_notification") as mock_send:
                self.command.handle(dry_run=False, verbosity=1)

        # Should not send any notifications
        mock_send.assert_not_called()

    def test_handles_finalized_logsheets(self):
        """Test that finalized logsheets are ignored."""
        # Mark aging logsheet as finalized
        self.aging_logsheet.finalized = True
        self.aging_logsheet.save()

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_notification") as mock_send:
                self.command.handle(dry_run=False, verbosity=1)

        # Should not send notifications for finalized logsheets
        mock_send.assert_not_called()

    @patch("duty_roster.management.commands.notify_aging_logsheets.send_mail")
    def test_sends_email_notification(self, mock_send_mail):
        """Test that email notifications are sent."""
        with patch("sys.stdout", new_callable=StringIO):
            self.command.handle(verbosity=1)

        # Should send email
        mock_send_mail.assert_called_once()
        args, kwargs = mock_send_mail.call_args

        # Check email content (using keyword arguments)
        subject = kwargs["subject"]
        message = kwargs["message"]
        kwargs["from_email"]
        recipient_list = kwargs["recipient_list"]

        assert "Aging Logsheet" in subject
        # The message contains the creation date, not the log date
        assert str(self.aging_logsheet.airfield) in message
        assert self.duty_member.email in recipient_list

    def test_creates_in_app_notification(self):
        """Test that in-app notifications are created."""
        with patch("sys.stdout", new_callable=StringIO):
            self.command.handle(verbosity=1)

        # Should create notification
        notification = Notification.objects.get(user=self.duty_member)
        assert "aging logsheet" in notification.message.lower()
        assert "1 aging logsheet(s)" in notification.message


class TestLateSPRsCommand(TransactionTestCase):
    """Test the late SPRs notification command."""

    def setUp(self):
        """Set up test data."""
        # Create instructor and student as Member instances
        self.instructor = Member.objects.create(
            username="instructor",
            email="instructor@test.com",
            first_name="Test",
            last_name="Instructor",
            membership_status="Full Member",
        )

        self.student = Member.objects.create(
            username="student",
            email="student@test.com",
            first_name="Test",
            last_name="Student",
            membership_status="Full Member",
        )

        # Create flight requiring SPR (8 days ago)
        flight_date = timezone.now().date() - timedelta(days=8)
        airfield = Airfield.objects.create(identifier="KFRR", name="KFRR Field")
        logsheet = Logsheet.objects.create(
            log_date=flight_date,
            airfield=airfield,
            created_by=self.instructor,
            finalized=True,
        )

        self.flight = Flight.objects.create(
            logsheet=logsheet,
            pilot=self.student,
            instructor=self.instructor,
            flight_type="dual",
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            airfield=airfield,
        )

        self.command = LateSPRsCommand()

    def test_identifies_overdue_sprs(self):
        """Test that command identifies flights without SPRs."""
        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(
                self.command, "_send_notification", return_value="emailed"
            ) as mock_send:
                self.command.handle(dry_run=False, verbosity=1)

        # Should identify overdue SPR
        mock_send.assert_called_once()
        call_args = mock_send.call_args[0]
        instructor, spr_data = call_args

        assert instructor == self.instructor
        assert len(spr_data) == 1
        assert spr_data[0]["flight"] == self.flight
        assert spr_data[0]["escalation_level"] == "NOTICE"  # 7 days = NOTICE level

    def test_escalation_levels(self):
        """Test different escalation levels based on days outstanding."""
        # A flight 15 days old with no report (should be REMINDER)
        old_date = timezone.now().date() - timedelta(days=15)
        old_airfield = Airfield.objects.create(identifier="KXYZ", name="Old Field")
        old_logsheet = Logsheet.objects.create(
            log_date=old_date,
            airfield=old_airfield,
            created_by=self.instructor,
            finalized=True,
        )

        Flight.objects.create(
            logsheet=old_logsheet,
            pilot=self.student,
            instructor=self.instructor,
            flight_type="dual",
            launch_time=time(9, 0),
            landing_time=time(10, 0),
            airfield=old_airfield,
        )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(
                self.command, "_send_notification", return_value="emailed"
            ) as mock_send:
                self.command.handle(dry_run=False, verbosity=1)

        # Should have one call with both flights grouped together
        assert mock_send.call_count == 1

        # Check that both escalation levels are present in the data
        call_args = mock_send.call_args[0]
        instructor, spr_data = call_args

        escalation_levels = [spr["escalation_level"] for spr in spr_data]
        assert "NOTICE" in escalation_levels  # 8 days = NOTICE
        assert "REMINDER" in escalation_levels  # 15 days = REMINDER

    def test_ignores_flights_with_sprs(self):
        """Test that flights with SPRs are not flagged."""
        # Create SPR for the flight
        InstructionReport.objects.create(
            report_date=self.flight.logsheet.log_date,
            instructor=self.instructor,
            student=self.student,
            report_text="Test SPR",
        )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_notification") as mock_send:
                self.command.handle(dry_run=True, verbosity=1)

        # Should not send notifications in dry run mode
        mock_send.assert_not_called()


# The report is not sent while e-mail dev mode is on, and a developer's .env
# may turn it on.
@override_settings(EMAIL_DEV_MODE=False)
class TestDutyDelinquentsCommand(TestCase):
    """Test the duty delinquents report command."""

    def setUp(self):
        """Set up test data."""

        # Create flying and non-flying members directly
        self.flying_member = Member.objects.create(
            username="flying_member",
            email="flyer@test.com",
            first_name="Flying",
            last_name="Member",
            membership_status="Full Member",
            joined_club=timezone.now().date()
            - timedelta(days=365),  # Joined a year ago
        )

        self.non_flying_member = Member.objects.create(
            username="non_flying_member",
            email="nonflyer@test.com",
            first_name="Non Flying",
            last_name="Member",
            membership_status="Full Member",
            joined_club=timezone.now().date() - timedelta(days=365),
        )

        # Create flights for flying member (but no duty)
        for i in range(5):
            flight_date = timezone.now().date() - timedelta(days=30 + i * 10)
            af = Airfield.objects.create(identifier=f"AF{i}", name=f"Field {i}")
            ls = Logsheet.objects.create(
                log_date=flight_date,
                airfield=af,
                created_by=self.flying_member,
                finalized=True,
            )

            Flight.objects.create(
                logsheet=ls,
                pilot=self.flying_member,
                flight_type="solo",
                launch_time=time(10, 0),
                landing_time=time(11, 0),
                airfield=af,
            )

        self.command = DutyDelinquentsCommand()

    def test_identifies_delinquent_members(self):
        """Test that flying members without duty are identified."""
        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12, min_flights=1, dry_run=False, verbosity=1
                )

        # Should identify flying member as delinquent
        mock_send.assert_called_once()
        delinquent_data = mock_send.call_args[0][0]

        # Flying member should be in delinquents
        delinquent_members = [data["member"] for data in delinquent_data]
        assert self.flying_member in delinquent_members

        # Non-flying member should not be in delinquents (no flights)
        assert self.non_flying_member not in delinquent_members

    def test_excludes_members_with_duty(self):
        """Test that members who performed actual duty are not flagged."""
        # Create ACTUAL performed duty (Logsheet) for flying member within lookback period
        # Command checks Logsheet duty_officer, not DutyAssignment (scheduled duty)
        duty_date = timezone.now().date() - timedelta(days=60)  # 2 months ago
        airfield = Airfield.objects.create(identifier="DUTY", name="Duty Field")

        # Create a finalized logsheet with flying member as duty officer (actual performed duty)
        Logsheet.objects.create(
            log_date=duty_date,
            duty_officer=self.flying_member,
            airfield=airfield,
            finalized=True,
            created_by=self.flying_member,
        )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12, min_flights=1, dry_run=False, verbosity=1
                )

        # Flying member should NOT be delinquent since they performed actual duty
        # No delinquent members found, so no report should be sent
        mock_send.assert_not_called()

    def test_configurable_parameters(self):
        """Test that command parameters work correctly."""
        # Test with stricter minimum flights requirement
        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12,
                    min_flights=10,  # Require 10+ flights
                    dry_run=False,
                    verbosity=1,
                )

        # Flying member only has 5 flights, so shouldn't be considered actively flying
        # Therefore no report should be sent at all
        mock_send.assert_not_called()

    def test_excludes_new_members(self):
        """Test that recently joined members are excluded."""
        # Create new member who joined recently
        new_member = Member.objects.create(
            username="new_member",
            email="new@test.com",
            first_name="New",
            last_name="Member",
            membership_status="Full Member",
            joined_club=timezone.now().date() - timedelta(days=30),  # Joined recently
        )

        # Add flights for new member
        af_new = Airfield.objects.create(identifier="ANew", name="New Field")
        ls_new = Logsheet.objects.create(
            log_date=timezone.now().date() - timedelta(days=15),
            airfield=af_new,
            created_by=new_member,
            finalized=True,
        )

        Flight.objects.create(
            logsheet=ls_new,
            pilot=new_member,
            flight_type="solo",
            launch_time=time(10, 0),
            landing_time=time(11, 0),
            airfield=af_new,
        )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12, min_flights=1, dry_run=False, verbosity=1
                )

        # Should identify only the flying member (new member excluded)
        mock_send.assert_called_once()
        delinquent_data = mock_send.call_args[0][0]
        delinquent_members = [data["member"] for data in delinquent_data]
        assert new_member not in delinquent_members

    def test_recipient_filtering_active_member_managers_only(self):
        """Test that reports are sent only to active member managers with member_manager=True."""
        # Clear existing member managers to have clean test
        Member.objects.filter(member_manager=True).update(member_manager=False)

        # Create member managers with different statuses
        active_member_manager = Member.objects.create(
            username="active_mm",
            email="active_mm@test.com",
            first_name="Active",
            last_name="Manager",
            membership_status="Full Member",
            member_manager=True,
            joined_club=timezone.now().date() - timedelta(days=365),
        )

        inactive_member_manager = Member.objects.create(
            username="inactive_mm",
            email="inactive_mm@test.com",
            first_name="Inactive",
            last_name="Manager",
            membership_status="Inactive",  # Use inactive status
            member_manager=True,
            joined_club=timezone.now().date() - timedelta(days=365),
        )

        regular_member = Member.objects.create(
            username="regular",
            email="regular@test.com",
            first_name="Regular",
            last_name="Member",
            membership_status="Full Member",
            member_manager=False,  # Not a member manager
            joined_club=timezone.now().date() - timedelta(days=365),
        )

        # Create delinquent data for testing
        test_delinquents = [
            {
                "member": self.flying_member,
                "flight_count": 5,
                "most_recent_flight": timezone.now().date() - timedelta(days=30),
                "membership_duration": "1 year(s), 0 month(s)",
            }
        ]

        # Mock the send_mail function to capture recipients
        with patch(
            "duty_roster.management.commands.report_duty_delinquents.send_mail"
        ) as mock_mail:
            with patch(
                "duty_roster.management.commands.report_duty_delinquents.Notification.objects.create"
            ) as mock_notification:
                # Call _send_delinquency_report directly
                self.command._send_delinquency_report(
                    test_delinquents, 12, timezone.now().date()
                )

        # Verify only active member manager received email
        mock_mail.assert_called_once()
        recipient_list = mock_mail.call_args[1]["recipient_list"]

        # Should contain only the active member manager's email
        expected_recipients = [active_member_manager.email]
        assert recipient_list == expected_recipients
        assert inactive_member_manager.email not in recipient_list
        assert regular_member.email not in recipient_list

        # Verify only active member manager got in-app notification
        mock_notification.assert_called_once()
        notification_call = mock_notification.call_args[1]
        assert notification_call["user"] == active_member_manager

    def test_treasurer_exempt_from_delinquency(self):
        """Test that treasurer is excluded from duty delinquency report."""
        # Create treasurer who is actively flying but hasn't done duty
        treasurer = Member.objects.create(
            username="treasurer",
            email="treasurer@test.com",
            first_name="Club",
            last_name="Treasurer",
            membership_status="Full Member",
            treasurer=True,  # Mark as treasurer
            joined_club=timezone.now().date() - timedelta(days=365),
        )

        # Give treasurer flights (actively flying)
        af_tres = Airfield.objects.create(identifier="ATres", name="Treasurer Field")
        ls_tres = Logsheet.objects.create(
            log_date=timezone.now().date() - timedelta(days=30),
            airfield=af_tres,
            created_by=treasurer,
            finalized=True,
        )

        for i in range(5):  # Create 5 flights
            Flight.objects.create(
                logsheet=ls_tres,
                pilot=treasurer,
                flight_type="solo",
                launch_time=time(10 + i, 0),
                landing_time=time(11 + i, 0),
                airfield=af_tres,
            )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12, min_flights=3, dry_run=False, verbosity=1
                )

        # Should NOT include treasurer in delinquent list (even though they haven't done duty)
        mock_send.assert_called_once()
        delinquent_data = mock_send.call_args[0][0]
        delinquent_members = [data["member"] for data in delinquent_data]
        assert treasurer not in delinquent_members

    def test_emeritus_exempt_from_delinquency(self):
        """Test that emeritus members are excluded from duty delinquency report."""
        # Create emeritus member who is actively flying but hasn't done duty
        emeritus = Member.objects.create(
            username="emeritus",
            email="emeritus@test.com",
            first_name="Emeritus",
            last_name="Member",
            membership_status="Emeritus Member",  # Honorary status
            joined_club=timezone.now().date() - timedelta(days=3650),  # 10 years
        )

        # Give emeritus member flights (actively flying)
        af_emer = Airfield.objects.create(identifier="AEmer", name="Emeritus Field")
        ls_emer = Logsheet.objects.create(
            log_date=timezone.now().date() - timedelta(days=30),
            airfield=af_emer,
            created_by=emeritus,
            finalized=True,
        )

        for i in range(5):  # Create 5 flights
            Flight.objects.create(
                logsheet=ls_emer,
                pilot=emeritus,
                flight_type="solo",
                launch_time=time(10 + i, 0),
                landing_time=time(11 + i, 0),
                airfield=af_emer,
            )

        with patch("sys.stdout", new_callable=StringIO):
            with patch.object(self.command, "_send_delinquency_report") as mock_send:
                self.command.handle(
                    lookback_months=12, min_flights=3, dry_run=False, verbosity=1
                )

        # Should NOT include emeritus member in delinquent list
        mock_send.assert_called_once()
        delinquent_data = mock_send.call_args[0][0]
        delinquent_members = [data["member"] for data in delinquent_data]
        assert emeritus not in delinquent_members


# The completion line of ``cleanup_old_notifications`` with nothing after it.
COMPLETED_LAST = r"Completed cleanup_old_notifications in [\d.]+s\s*$"


class TestCleanupNotificationsCommand(TransactionTestCase):
    """Test the old notifications cleanup command."""

    def setUp(self):
        """Set up test data."""
        # Create test users
        self.user1 = Member.objects.create(
            username="user1",
            email="user1@test.com",
            first_name="User",
            last_name="One",
            membership_status="Full Member",
        )

        self.user2 = Member.objects.create(
            username="user2",
            email="user2@test.com",
            first_name="User",
            last_name="Two",
            membership_status="Full Member",
        )

        # Create old notifications (65 days old)
        old_time = timezone.now() - timedelta(days=65)
        self.old_dismissed = Notification.objects.create(
            user=self.user1,
            message="Old dismissed notification",
            dismissed=True,
            created_at=old_time,
        )

        self.old_undismissed = Notification.objects.create(
            user=self.user1,
            message="Old undismissed notification",
            dismissed=False,
            created_at=old_time,
        )

        # Create recent notifications (30 days old)
        recent_time = timezone.now() - timedelta(days=30)
        self.recent_dismissed = Notification.objects.create(
            user=self.user2,
            message="Recent dismissed notification",
            dismissed=True,
            created_at=recent_time,
        )

        self.recent_undismissed = Notification.objects.create(
            user=self.user2,
            message="Recent undismissed notification",
            dismissed=False,
            created_at=recent_time,
        )

        self.command = CleanupNotificationsCommand()

    def test_identifies_old_notifications(self):
        """Test that command identifies notifications older than 60 days."""
        command = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command.stdout = mock_stdout
            result = command.handle(dry_run=True, verbosity=2)
            output = mock_stdout.getvalue()

        # Should identify 2 old notifications (both dismissed and undismissed)
        assert "Found 2 old notification(s)" in output
        assert "1 dismissed, 1 undismissed" in output
        assert "Would purge 2 notification(s)" in output
        # The count is reported in the output; nothing is returned (#1394).
        assert result is None

    def test_purges_old_notifications_only(self):
        """Test that only old notifications are deleted, recent ones preserved."""
        # Verify initial state
        assert Notification.objects.count() == 4

        command = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command.stdout = mock_stdout
            command.handle(dry_run=False, verbosity=1)

        # Should have deleted 2 old notifications, kept 2 recent ones
        remaining = Notification.objects.all()
        assert remaining.count() == 2

        # Recent notifications should still exist
        assert self.recent_dismissed in remaining
        assert self.recent_undismissed in remaining

        # Old notifications should be gone
        assert self.old_dismissed not in remaining
        assert self.old_undismissed not in remaining

    def test_custom_days_parameter(self):
        """Test that custom days parameter works correctly."""
        command1 = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command1.stdout = mock_stdout
            # Use 40 days cutoff - should delete 65-day old notifications
            command1.handle(days=40, dry_run=True, verbosity=1)
            output = mock_stdout.getvalue()

        # Should still find 2 old notifications (65 > 40)
        assert "Would purge 2 notification(s) older than 40 days" in output

        command2 = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command2.stdout = mock_stdout
            # Use 70 days cutoff - should delete nothing
            command2.handle(days=70, dry_run=True, verbosity=1)
            output = mock_stdout.getvalue()

        # Should find no notifications to delete (65 < 70)
        assert "No old notifications found to purge" in output
        assert "Would purge" not in output

    def test_handles_no_old_notifications(self):
        """Test behavior when no old notifications exist."""
        # Delete old notifications, keep only recent ones
        Notification.objects.filter(
            created_at__lt=timezone.now() - timedelta(days=60)
        ).delete()

        # Create fresh command instance and override stdout
        command = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command.stdout = mock_stdout
            result = command.handle(dry_run=False, verbosity=1)
            output = mock_stdout.getvalue()

        assert "No old notifications found to purge" in output
        assert result is None

    def test_dry_run_does_not_delete(self):
        """Test that dry run mode does not actually delete notifications."""
        initial_count = Notification.objects.count()

        command = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command.stdout = mock_stdout
            command.handle(dry_run=True, verbosity=1)

        # Count should be unchanged in dry run
        assert Notification.objects.count() == initial_count

    def test_purges_both_dismissed_and_undismissed(self):
        """Test that both dismissed and undismissed old notifications are purged."""
        command = CleanupNotificationsCommand()

        with StringIO() as mock_stdout:
            command.stdout = mock_stdout
            command.handle(dry_run=False, verbosity=1)

        # Both old notifications should be gone regardless of dismissed status
        assert not Notification.objects.filter(pk=self.old_dismissed.pk).exists()
        assert not Notification.objects.filter(pk=self.old_undismissed.pk).exists()

    def test_purge_through_call_command_exits_cleanly(self):
        """A run that purges something finishes without an error (#1394).

        Django writes whatever ``handle`` returns to stdout, so this has to
        go through ``call_command``; calling ``handle`` directly skips that.
        """
        out = StringIO()

        result = call_command("cleanup_old_notifications", stdout=out)

        assert result is None
        assert Notification.objects.count() == 2
        output = out.getvalue()
        assert "Successfully purged 2 notification(s)" in output
        assert "Completed cleanup_old_notifications" in output
        # The last thing written is the completion line, not a bare count.
        assert re.search(COMPLETED_LAST, output)

    def test_purge_from_the_command_line_exits_cleanly(self):
        """The same with Django's own output wrapper, as ``manage.py`` uses.

        With no ``stdout`` option the return value goes to Django's
        ``OutputWrapper``, which failed differently on a count
        (``AttributeError``, not the ``TypeError`` a ``StringIO`` gives).
        """
        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            result = call_command("cleanup_old_notifications")

        assert result is None
        assert Notification.objects.count() == 2
        assert re.search(COMPLETED_LAST, mock_stdout.getvalue())

    def test_dry_run_through_call_command_exits_cleanly(self):
        """A dry run with something to purge finishes without an error (#1394)."""
        out = StringIO()

        result = call_command("cleanup_old_notifications", dry_run=True, stdout=out)

        assert result is None
        assert Notification.objects.count() == 4
        output = out.getvalue()
        assert "Would purge 2 notification(s)" in output
        assert re.search(COMPLETED_LAST, output)

    def test_nothing_to_purge_through_call_command_exits_cleanly(self):
        """A run with nothing old enough finishes without an error."""
        out = StringIO()

        result = call_command("cleanup_old_notifications", days=70, stdout=out)

        assert result is None
        assert Notification.objects.count() == 4
        assert "No old notifications found to purge" in out.getvalue()


class TestCronJobIntegration(TransactionTestCase):
    """Test integration aspects of the CronJob system."""

    def test_commands_use_base_cronjob(self):
        """Test that all notification commands inherit from BaseCronJobCommand."""
        from utils.management.commands.base_cronjob import BaseCronJobCommand

        # All notification commands should inherit from BaseCronJobCommand
        assert issubclass(AgingLogsheetsCommand, BaseCronJobCommand)
        assert issubclass(LateSPRsCommand, BaseCronJobCommand)
        assert issubclass(DutyDelinquentsCommand, BaseCronJobCommand)
        assert issubclass(CleanupNotificationsCommand, BaseCronJobCommand)

    def test_commands_have_job_names(self):
        """Test that all commands define job_name."""
        aging_cmd = AgingLogsheetsCommand()
        late_spr_cmd = LateSPRsCommand()
        duty_cmd = DutyDelinquentsCommand()
        cleanup_cmd = CleanupNotificationsCommand()

        assert hasattr(aging_cmd, "job_name")
        assert hasattr(late_spr_cmd, "job_name")
        assert hasattr(duty_cmd, "job_name")
        assert hasattr(cleanup_cmd, "job_name")

        assert aging_cmd.job_name is not None
        assert late_spr_cmd.job_name is not None
        assert duty_cmd.job_name is not None
        assert cleanup_cmd.job_name is not None

    def test_distributed_locking_prevents_overlap(self):
        """Test that distributed locking prevents overlapping executions."""
        # Create lock for aging logsheets command
        CronJobLock.objects.create(
            job_name="notify_aging_logsheets",
            locked_by="test-pod-123",
            locked_at=timezone.now(),
            expires_at=timezone.now() + timedelta(hours=1),
        )

        # Try to run command - should be blocked by existing lock, and
        # must not exit as if it had run (#1326).
        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            with pytest.raises(CommandError, match="did not run"):
                call_command("notify_aging_logsheets", verbosity=1)

        output = mock_stdout.getvalue()
        assert "already running" in output.lower()

    def test_dry_run_mode_available(self):
        """Test that all commands support dry-run mode."""
        commands = [
            "notify_aging_logsheets",
            "notify_late_sprs",
            "report_duty_delinquents",
            "cleanup_old_notifications",
        ]

        for cmd_name in commands:
            with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
                call_command(cmd_name, dry_run=True, verbosity=2)

            output = mock_stdout.getvalue()
            assert "DRY RUN" in output.upper()

    def test_verbosity_controls_output(self):
        """Test that verbosity levels control output detail."""
        # Test low verbosity (minimal output)
        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            call_command("notify_aging_logsheets", verbosity=0, dry_run=True)

        low_output = mock_stdout.getvalue()

        # Test high verbosity (detailed output)
        with patch("sys.stdout", new_callable=StringIO) as mock_stdout:
            call_command("notify_aging_logsheets", verbosity=2, dry_run=True)

        high_output = mock_stdout.getvalue()

        # High verbosity should produce more output
        assert len(high_output) >= len(low_output)


class TestNotificationDedupe(TransactionTestCase):
    """Test deduplication of aging-logsheet notifications (issue #1005)."""

    def test_dedupe_ignores_non_aging_notifications(self):
        """Non-aging notifications for the same member must survive dedup."""
        member = Member.objects.create(
            username="iso_test",
            email="iso@test.com",
            first_name="Iso",
            last_name="Test",
        )

        # Create a non-aging notification that should NOT be affected
        Notification.objects.create(
            user=member, message="Other important notice", url="/other/"
        )
        Notification.objects.filter(user=member).count()

        # Also create aging notifications to dedupe
        self._create_aging_notifications(member, count=2)
        total_before = Notification.objects.count()  # non-aging + 2 aging

        command = AgingLogsheetsCommand()

        # Directly test dedup behavior (dedup logic doesn't depend on log sheet data)
        with patch("sys.stdout", new_callable=StringIO):
            command._upsert_aging_notification(member, count=3)

        # The non-aging notification must still exist
        other = Notification.objects.filter(
            user=member, message__icontains="Other important notice"
        )
        self.assertTrue(other.exists())

        # Total should be: 1 non-aging + 1 deduped aging = total_before - 1
        remaining_for_user = Notification.objects.filter(user=member)
        self.assertEqual(remaining_for_user.count(), total_before - 1)

    def test_upsert_creates_when_none_exist(self):
        """When no aging notifications exist, a new one is created."""
        member = Member.objects.create(
            username="create_test", email="create@test.com", first_name="Create"
        )

        self.assertEqual(Notification.objects.filter(user=member).count(), 0)

        command = AgingLogsheetsCommand()
        with patch("sys.stdout", new_callable=StringIO):
            result = command._upsert_aging_notification(member, count=1)

        self.assertIsNotNone(result)
        self.assertEqual(
            result.message, "You have 1 aging logsheet(s) that need finalization"
        )
        self.assertEqual(member.notifications.count(), 1)

    def test_upsert_updates_count(self):
        """When one aging notification exists, its count is updated."""
        member = Member.objects.create(
            username="update_test", email="update@test.com", first_name="Update"
        )

        # Create one aging notification with old count
        self._create_aging_notifications(member, count=1)
        old_notification = Notification.objects.get(user=member)
        self.assertIn("1 aging logsheet", old_notification.message)

        command = AgingLogsheetsCommand()
        result = command._upsert_aging_notification(member, count=5)

        # The same notification should be updated (not a new one created)
        self.assertEqual(result.id, old_notification.id)
        self.assertIn("5 aging logsheet", result.message)

    def test_upsert_removes_extras(self):
        """When multiple aging notifications exist, extras are deleted."""
        member = Member.objects.create(
            username="remove_test", email="remove@test.com", first_name="Remove"
        )

        self._create_aging_notifications(member, count=5)
        self.assertEqual(Notification.objects.filter(user=member).count(), 5)

        command = AgingLogsheetsCommand()
        result = command._upsert_aging_notification(member, count=3)

        # Only one notification should remain
        remaining = Notification.objects.filter(user=member)
        self.assertEqual(remaining.count(), 1)
        last_remaining = remaining.first()
        assert last_remaining is not None
        self.assertIsNotNone(result)
        self.assertEqual(result.id, last_remaining.id)

    def _create_aging_notifications(self, member, count=3):
        """Create *count* aging-logsheet in-app notifications for a member."""
        base = timezone.now() - timedelta(hours=count)
        for i in range(count):
            Notification.objects.create(
                user=member,
                message=f"You have {i + 1} aging logsheet(s) that need finalization",
                url="/logsheet/",
                created_at=base + timedelta(hours=i),
            )
