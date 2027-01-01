"""
Tests for send_duty_preop_emails management command.

Tests the HTML email generation with all the new features:
- HTML and plain text templates
- Students requesting instruction
- Members planning to fly (ops intent)
- Site configuration (logo, club name)
- Role titles from siteconfig
"""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from duty_roster.models import (
    DutyAssignment,
    GliderReservation,
    InstructionSlot,
    OpsIntent,
)
from logsheet.models import Glider, MaintenanceDeadline, MaintenanceIssue, Towplane
from members.models import Member
from siteconfig.models import SiteConfiguration
from utils.models import CronJobLock


@pytest.fixture
def site_config(db):
    """Create site configuration for tests."""
    return SiteConfiguration.objects.create(
        club_name="Test Soaring Club",
        club_nickname="Test Club",
        domain_name="test.manage2soar.com",
        club_abbreviation="TSC",
        duty_officer_title="Duty Officer",
        assistant_duty_officer_title="Assistant DO",
        towpilot_title="Tow Pilot",
        instructor_title="Instructor",
    )


@pytest.fixture
def members(db):
    """Create test members for duty assignments."""
    instructor = Member.objects.create(
        username="john_instructor",
        first_name="John",
        last_name="Instructor",
        email="john@example.com",
        membership_status="Full Member",
    )
    tow_pilot = Member.objects.create(
        username="jane_towpilot",
        first_name="Jane",
        last_name="Towpilot",
        email="jane@example.com",
        membership_status="Full Member",
    )
    duty_officer = Member.objects.create(
        username="bob_officer",
        first_name="Bob",
        last_name="Officer",
        email="bob@example.com",
        membership_status="Full Member",
    )
    student = Member.objects.create(
        username="sally_student",
        first_name="Sally",
        last_name="Student",
        email="sally@example.com",
        membership_status="Student",
    )
    private_owner = Member.objects.create(
        username="pete_private",
        first_name="Pete",
        last_name="Private",
        email="pete@example.com",
        membership_status="Full Member",
    )
    return {
        "instructor": instructor,
        "tow_pilot": tow_pilot,
        "duty_officer": duty_officer,
        "student": student,
        "private_owner": private_owner,
    }


@pytest.fixture
def tomorrow():
    """Return tomorrow's date."""
    return date.today() + timedelta(days=1)


@pytest.fixture
def duty_assignment(db, members, tomorrow):
    """Create a duty assignment for tomorrow."""
    return DutyAssignment.objects.create(
        date=tomorrow,
        is_scheduled=True,
        instructor=members["instructor"],
        tow_pilot=members["tow_pilot"],
        duty_officer=members["duty_officer"],
    )


@pytest.fixture
def glider(db):
    """Create a test glider."""
    return Glider.objects.create(
        competition_number="TS",
        n_number="N12345",
        make="Schleicher",
        model="ASK-21",
    )


@pytest.fixture
def towplane(db):
    """Create a test towplane."""
    return Towplane.objects.create(
        n_number="N54321",
        name="Test Towplane",
    )


@pytest.mark.django_db
@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_DEV_MODE=False,
    DEFAULT_FROM_EMAIL="noreply@example.com",
)
def test_preop_does_not_send_while_locked_or_in_dry_run(
    site_config, duty_assignment, tomorrow
):
    CronJobLock.objects.create(
        job_name="send_duty_preop_emails",
        locked_by="another-worker",
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    with pytest.raises(CommandError, match="lock is held by another-worker"):
        call_command("send_duty_preop_emails", date=tomorrow.isoformat())

    out = StringIO()
    call_command(
        "send_duty_preop_emails", date=tomorrow.isoformat(), dry_run=True, stdout=out
    )
    assert "Would send" in out.getvalue()
    assert not mail.outbox


@pytest.mark.django_db
class TestSendDutyPreopEmails:
    """Tests for the send_duty_preop_emails management command."""

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_sends_html_email(self, site_config, duty_assignment, tomorrow):
        """Test that command sends HTML email with proper structure.

        Each crew member receives an individual email with their personalized
        ICS calendar attachment. All emails have the same content but different
        recipients and ICS files.
        """
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # Check individual emails were sent to each crew member
        assert (
            len(mail.outbox) == 3
        )  # One per crew member (instructor, tow_pilot, duty_officer)

        # Verify all recipients received an email
        all_recipients = [email.to[0] for email in mail.outbox]
        assert "john@example.com" in all_recipients  # instructor
        assert "jane@example.com" in all_recipients  # tow_pilot
        assert "bob@example.com" in all_recipients  # duty_officer

        # Check the first email for proper structure
        email = mail.outbox[0]

        # Check basic email properties
        assert f"Pre-Ops Report for {tomorrow}" in email.subject
        assert email.from_email == "noreply@test.com"
        assert len(email.to) == 1  # Individual recipient

        # Check HTML content exists
        assert len(email.alternatives) == 1
        html_content = email.alternatives[0][0]
        assert "text/html" in email.alternatives[0][1]

        # Check HTML structure
        assert "Pre-Operations Report" in html_content
        assert "Test Soaring Club" in html_content
        assert "Assigned Duty Crew" in html_content

        # Check ICS attachment is present and personalized to the crew member
        assert len(email.attachments) == 1
        attachment = email.attachments[0]
        assert attachment[0].startswith("duty-")
        assert attachment[0].endswith(".ics")
        assert "text/calendar" in attachment[2]
        ics_text = (
            attachment[1].decode("utf-8")
            if isinstance(attachment[1], bytes)
            else attachment[1]
        )
        # Unfold iCalendar line continuations (RFC 5545 folded at 75 chars)
        ics_unfolded = ics_text.replace("\r\n ", "").replace("\r\n\t", "")
        assert "BEGIN:VCALENDAR" in ics_unfolded
        # Crew ICS must include the "Assigned to:" personalization line
        assert "Assigned to:" in ics_unfolded

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_duty_crew(self, site_config, duty_assignment, members, tomorrow):
        """Test that all duty crew members are listed in the email."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        # Check crew members are listed
        assert "John Instructor" in html_content
        assert "Jane Towpilot" in html_content
        assert "Bob Officer" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_instruction_requests(
        self, site_config, duty_assignment, members, tomorrow
    ):
        """Test that students requesting instruction are listed."""
        # Create an instruction request
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["student"],
            status="confirmed",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        assert "Students Requesting Instruction" in html_content
        assert "Sally Student" in html_content
        assert "confirmed" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_ops_intent(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Test that members planning to fly are listed."""
        # Create an ops intent
        OpsIntent.objects.create(
            member=members["private_owner"],
            date=tomorrow,
            available_as=["private"],
            glider=glider,
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        assert "Members Planning to Fly" in html_content
        assert "Pete Private" in html_content
        assert "Fly Private Glider" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_grounded_aircraft(
        self, site_config, duty_assignment, glider, towplane, tomorrow
    ):
        """Test that grounded aircraft are listed."""
        # Create grounded issues
        MaintenanceIssue.objects.create(
            glider=glider,
            description="Canopy crack",
            grounded=True,
            resolved=False,
        )
        MaintenanceIssue.objects.create(
            towplane=towplane,
            description="Engine issue",
            grounded=True,
            resolved=False,
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        assert "Grounded Aircraft" in html_content
        assert "Canopy crack" in html_content
        assert "Engine issue" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_maintenance_deadlines(
        self, site_config, duty_assignment, glider, tomorrow
    ):
        """Test that upcoming maintenance deadlines are listed."""
        MaintenanceDeadline.objects.create(
            glider=glider,
            description="Annual inspection",
            due_date=tomorrow + timedelta(days=15),
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        assert "Maintenance Deadlines" in html_content
        assert "Annual inspection" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_expired_maintenance_deadline_warning(
        self, site_config, duty_assignment, glider, tomorrow
    ):
        """Expired maintenance deadlines should be highlighted separately."""
        MaintenanceDeadline.objects.create(
            glider=glider,
            description="annual",
            due_date=tomorrow - timedelta(days=40),
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]
        text_content = email.body

        assert "EXPIRED MAINTENANCE DEADLINES" in html_content
        assert "OVERDUE since" in html_content
        assert "Annual Inspection" in html_content
        assert "EXPIRED MAINTENANCE DEADLINES" in text_content
        assert "OVERDUE since" in text_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_duty_roster_url(self, site_config, duty_assignment, tomorrow):
        """Test that the duty roster URL is included."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]

        assert "View Duty Roster" in html_content
        assert "https://test.manage2soar.com/duty_roster/calendar/" in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_no_emojis_in_output(self, site_config, duty_assignment, tomorrow):
        """Test that no emojis are present in the email."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        html_content = email.alternatives[0][0]
        text_content = email.body

        # Common emojis that were in the old version
        emojis = ["🚨", "👥", "🎓", "🛩️", "📋", "💪", "🛑", "🗓️", "❌", "✅", "⚠️"]
        for emoji in emojis:
            assert emoji not in html_content, f"Found emoji {emoji} in HTML"
            assert emoji not in text_content, f"Found emoji {emoji} in text"

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_no_qualifying_ops(self, site_config, tomorrow):
        """Test that command handles the case where no qualifying ops assignment exists gracefully."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        output = out.getvalue()
        assert "No ops" in output
        assert len(mail.outbox) == 0

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_sends_email_for_confirmed_adhoc_day(self, site_config, members, tomorrow):
        """Confirmed ad-hoc days (is_scheduled=False, is_confirmed=True) get a pre-op email.

        Previously, the command filtered only on is_scheduled=True, so confirmed
        ad-hoc days were silently skipped.
        """
        DutyAssignment.objects.create(
            date=tomorrow,
            is_scheduled=False,
            is_confirmed=True,
            instructor=members["instructor"],
            tow_pilot=members["tow_pilot"],
            duty_officer=members["duty_officer"],
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        assert len(mail.outbox) == 3, (
            "Expected emails to crew for confirmed ad-hoc day; "
            f"command output: {out.getvalue()!r}"
        )
        assert "Email sent" in out.getvalue()

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_skips_unconfirmed_adhoc_day(self, site_config, members, tomorrow):
        """Unconfirmed ad-hoc days (is_scheduled=False, is_confirmed=False) are skipped."""
        DutyAssignment.objects.create(
            date=tomorrow,
            is_scheduled=False,
            is_confirmed=False,
            instructor=members["instructor"],
            tow_pilot=members["tow_pilot"],
            duty_officer=members["duty_officer"],
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        assert len(mail.outbox) == 0
        assert "No ops" in out.getvalue()

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_plain_text_fallback(self, site_config, duty_assignment, tomorrow):
        """Test that plain text version is included for email clients that don't support HTML."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        text_content = email.body

        # Check plain text has required sections
        assert "ASSIGNED DUTY CREW" in text_content
        assert "John Instructor" in text_content
        assert "View the full duty roster" in text_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=True,
        EMAIL_DEV_MODE_REDIRECT_TO="dev@example.com",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_dev_mode_redirect(self, site_config, duty_assignment, tomorrow):
        """Test that dev mode redirects emails properly."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        # In dev mode, email goes to dev address
        assert email.to == ["dev@example.com"]
        # Subject includes dev mode indicator
        assert email.subject.count("[DEV MODE]") == 1
        assert any(
            "(TO: john@example.com)" in message.subject for message in mail.outbox
        )

    @override_settings(EMAIL_DEV_MODE=True, EMAIL_DEV_MODE_REDIRECT_TO="")
    def test_dev_mode_without_redirect_skips_delivery(
        self, site_config, duty_assignment, tomorrow, mailoutbox
    ):
        errors = StringIO()
        call_command("send_duty_preop_emails", date=tomorrow.isoformat(), stderr=errors)

        assert not mailoutbox
        assert "Skipping pre-op emails" in errors.getvalue()

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        SITE_URL="https://test.manage2soar.com",
    )
    def test_from_email_fallback(self, site_config, duty_assignment, tomorrow):
        """Test that from_email falls back to domain from site config."""
        # Remove DEFAULT_FROM_EMAIL to test fallback
        with override_settings(DEFAULT_FROM_EMAIL=None):
            out = StringIO()
            call_command(
                "send_duty_preop_emails",
                date=tomorrow.strftime("%Y-%m-%d"),
                stdout=out,
            )

            email = mail.outbox[0]
            assert "noreply@test.manage2soar.com" in email.from_email

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="board-bounces-bounces@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_from_email_derives_noreply_local_part(
        self, site_config, duty_assignment, tomorrow
    ):
        """Sender should use noreply@domain regardless of configured local-part."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        assert email.from_email == "noreply@test.com"

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="invalid-sender",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_from_email_invalid_default_uses_site_domain_fallback(
        self, site_config, duty_assignment, tomorrow
    ):
        """Invalid DEFAULT_FROM_EMAIL should fall back to config domain for sender."""
        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        email = mail.outbox[0]
        assert email.from_email == "noreply@test.manage2soar.com"

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_cc_students_requesting_instruction(
        self, site_config, duty_assignment, members, tomorrow
    ):
        """Test that students requesting instruction receive their own dedicated
        email with a generic Flying Day ICS (not a crew-role ICS for someone else)."""
        # Create an instruction slot for the student
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["student"],
            status="confirmed",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # 3 crew emails + 1 student email
        assert len(mail.outbox) == 4

        # Crew emails should have no CC
        for crew_email in mail.outbox[:3]:
            assert crew_email.cc == []

        # Student should receive their own dedicated email — select by address,
        # not by index, so this remains valid if crew roster size changes.
        student_email = next(
            e for e in mail.outbox if e.to == [members["student"].email]
        )
        assert student_email.cc == []

        # Student's ICS should be the generic flying-day type, not a crew-role ICS
        assert len(student_email.attachments) == 1
        attachment = student_email.attachments[0]
        assert attachment[0].startswith("flying-day-")
        assert attachment[0].endswith(".ics")
        ics_text = (
            attachment[1].decode("utf-8")
            if isinstance(attachment[1], bytes)
            else attachment[1]
        )
        # Generic flying-day ICS must not contain any crew member's name
        assert "Assigned to:" not in ics_text
        assert "SUMMARY:Flying Day" in ics_text

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_includes_glider_reservation_members(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Confirmed reservation members should receive participant emails."""
        GliderReservation.objects.create(
            member=members["private_owner"],
            glider=glider,
            date=tomorrow,
            status="confirmed",
            reservation_type="solo",
            time_preference="morning",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # 3 crew emails + 1 reservation participant email
        assert len(mail.outbox) == 4
        reservation_email = next(
            e for e in mail.outbox if e.to == [members["private_owner"].email]
        )
        assert reservation_email.cc == []
        assert len(reservation_email.attachments) == 1
        assert reservation_email.attachments[0][0].startswith("flying-day-")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_skips_non_confirmed_reservations(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Cancelled/no-show reservations should not produce participant emails."""
        GliderReservation.objects.create(
            member=members["private_owner"],
            glider=glider,
            date=tomorrow,
            status="cancelled",
            reservation_type="solo",
            time_preference="morning",
        )
        GliderReservation.objects.create(
            member=members["student"],
            glider=glider,
            date=tomorrow,
            status="no_show",
            reservation_type="solo",
            time_preference="afternoon",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # Only crew emails should be sent.
        assert len(mail.outbox) == 3
        all_recipients = [email.to[0] for email in mail.outbox]
        assert members["private_owner"].email not in all_recipients
        assert members["student"].email not in all_recipients

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_participant_email_excludes_duplicate_reservation_for_duty_crew(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Crew member with reservation should not get duplicate participant email."""
        GliderReservation.objects.create(
            member=members["instructor"],
            glider=glider,
            date=tomorrow,
            status="confirmed",
            reservation_type="solo",
            time_preference="morning",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # Still only the 3 crew emails.
        assert len(mail.outbox) == 3
        all_recipients = [email.to[0] for email in mail.outbox]
        assert all_recipients.count(members["instructor"].email) == 1

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_participant_email_includes_ops_intent_members(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Test that ops intent members receive their own dedicated email
        with a generic Flying Day ICS (not a crew-role ICS for someone else)."""
        # Create an ops intent
        OpsIntent.objects.create(
            member=members["private_owner"],
            date=tomorrow,
            available_as=["private"],
            glider=glider,
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # 3 crew emails + 1 ops intent email
        assert len(mail.outbox) == 4

        # Crew emails should have no CC
        for crew_email in mail.outbox[:3]:
            assert crew_email.cc == []

        # Ops intent member should receive their own dedicated email — select by
        # address, not by index.
        participant_email = next(
            e for e in mail.outbox if e.to == [members["private_owner"].email]
        )
        assert participant_email.cc == []

        # Participant's ICS should be the generic flying-day type
        assert len(participant_email.attachments) == 1
        attachment = participant_email.attachments[0]
        assert attachment[0].startswith("flying-day-")
        assert attachment[0].endswith(".ics")
        ics_text = (
            attachment[1].decode("utf-8")
            if isinstance(attachment[1], bytes)
            else attachment[1]
        )
        assert "Assigned to:" not in ics_text
        assert "SUMMARY:Flying Day" in ics_text

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_participant_email_dedupes_member_in_ops_intent_and_reservation(
        self, site_config, duty_assignment, members, glider, tomorrow
    ):
        """Signed-up flyer appearing in both sources should get one participant email."""
        OpsIntent.objects.create(
            member=members["private_owner"],
            date=tomorrow,
            available_as=["private"],
            glider=glider,
        )
        GliderReservation.objects.create(
            member=members["private_owner"],
            glider=glider,
            date=tomorrow,
            status="confirmed",
            reservation_type="guest",
            time_preference="afternoon",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        all_recipients = [email.to[0] for email in mail.outbox]
        assert all_recipients.count(members["private_owner"].email) == 1

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_participant_email_uses_participant_wording(
        self, site_config, duty_assignment, members, tomorrow
    ):
        """Test that participant emails use appropriate wording rather than
        'Duty Crew' / 'scheduled for duty' language meant for crew members."""
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["student"],
            status="confirmed",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        student_email = next(
            e for e in mail.outbox if e.to == [members["student"].email]
        )
        html_content = student_email.alternatives[0][0]

        # Participant wording should be present
        assert "plan to fly" in html_content or "Operations are planned" in html_content
        # Crew-only greeting should NOT appear in participant email.
        # Note: "Assigned Duty Crew" section header is acceptable (informational).
        assert "Hello Test Club Duty Crew" not in html_content
        assert "scheduled for duty" not in html_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_cc_excludes_duplicates_and_duty_crew(
        self, site_config, duty_assignment, members, tomorrow
    ):
        """Test that crew members don't receive a duplicate participant email,
        and non-crew participants receive exactly one dedicated email."""
        # Create instruction slot for the instructor (who is already in duty crew)
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["instructor"],  # Instructor is already a TO recipient
            status="confirmed",
        )
        # Also create a slot for a regular student
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["student"],
            status="pending",
        )

        # Clear outbox after slot creation (which may have triggered signals)
        mail.outbox.clear()

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # 3 crew emails + 1 student email (instructor NOT duplicated as participant)
        assert len(mail.outbox) == 4

        all_to = [e.to[0] for e in mail.outbox]
        # Instructor should appear exactly once (as their crew TO email only)
        assert all_to.count(members["instructor"].email) == 1
        # Student should appear exactly once (as participant TO email)
        assert all_to.count(members["student"].email) == 1

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=True,
        EMAIL_DEV_MODE_REDIRECT_TO="dev@example.com",
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_cc_in_dev_mode(self, site_config, duty_assignment, members, tomorrow):
        """Test that participant emails are correctly redirected in dev mode."""
        # Create an instruction slot
        InstructionSlot.objects.create(
            assignment=duty_assignment,
            student=members["student"],
            status="confirmed",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=tomorrow.strftime("%Y-%m-%d"),
            stdout=out,
        )

        # 3 crew emails + 1 student email, all redirected to dev address
        assert len(mail.outbox) == 4

        for email_obj in mail.outbox:
            # In dev mode, all emails should be redirected
            assert email_obj.to == ["dev@example.com"]
            assert email_obj.cc == []
            assert "[DEV MODE]" in email_obj.subject
            assert "TO:" in email_obj.subject

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
    )
    def test_participant_past_date_uses_summary_wording(
        self, site_config, members, glider
    ):
        """Participant emails for past dates should say 'summary of operations',
        not 'Operations are planned' (which is future-tense / incorrect)."""
        yesterday = date.today() - timedelta(days=1)

        past_assignment = DutyAssignment.objects.create(
            date=yesterday,
            is_scheduled=True,
            instructor=members["instructor"],
            duty_officer=members["duty_officer"],
            tow_pilot=members["tow_pilot"],
        )
        InstructionSlot.objects.create(
            assignment=past_assignment,
            student=members["student"],
            status="confirmed",
        )

        out = StringIO()
        call_command(
            "send_duty_preop_emails",
            date=yesterday.strftime("%Y-%m-%d"),
            stdout=out,
        )

        student_email = next(
            e for e in mail.outbox if e.to == [members["student"].email]
        )
        html_content = student_email.alternatives[0][0]
        text_content = student_email.body

        # Past-date participant wording must be the summary variant
        assert "summary of operations" in html_content
        assert "summary of operations" in text_content
        # Future-tense wording must NOT appear for a past date
        assert "Operations are planned" not in html_content
        assert "Operations are planned" not in text_content

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_DEV_MODE=False,
        DEFAULT_FROM_EMAIL="noreply@test.com",
        SITE_URL="https://test.manage2soar.com",
        TIME_ZONE="UTC",
    )
    @patch("siteconfig.timezone_utils.timezone.now")
    def test_default_date_uses_club_local_tomorrow(
        self, mock_now, site_config, members
    ):
        """When --date is omitted, target day should be based on club-local tomorrow."""
        site_config.club_timezone = "America/Los_Angeles"
        site_config.save(update_fields=["club_timezone"])

        # 01:30 UTC Jan 2 is Jan 1 in America/Los_Angeles, so local tomorrow is Jan 2.
        mock_now.return_value = datetime(2026, 1, 2, 1, 30, 0, tzinfo=dt_timezone.utc)

        local_tomorrow = date(2026, 1, 2)
        DutyAssignment.objects.create(
            date=local_tomorrow,
            is_scheduled=True,
            instructor=members["instructor"],
            tow_pilot=members["tow_pilot"],
            duty_officer=members["duty_officer"],
        )

        out = StringIO()
        call_command("send_duty_preop_emails", stdout=out)

        assert len(mail.outbox) == 3
        assert f"Pre-Ops Report for {local_tomorrow}" in mail.outbox[0].subject
