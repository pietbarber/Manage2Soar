"""Delivery rules of the two SPR reminder commands (issue #1313).

Covers ``notify_late_sprs`` and ``notify_pending_sprs``: repeated runs,
escalation and newly outstanding reports, instructors without an e-mail
address, failed sends and their retry, completed reports, separate
instructors, ``--dry-run`` and overlapping runs; the one consolidated
in-app notice (what it lists, when it is written, re-issued, dated and
retired, and how it is displayed); the records in ``SPRReminderState`` and
``SPRReminderObligation``; temporary and permanent e-mail failures and the
holds that follow them, refused recipients and how a run settles them at
its end, and a mail server that does not answer; errors that are not mail
failures; the receiver on ``InstructionReport``; and the first runs after
an upgrade from the text-based reminders.

The boundary tests pin which flights the overdue command picks up and at
which level, so that a change to the look-back window or to the thresholds
shows up as a failing test. The last sections cover the club-local date, the
"outstanding for N or more days" wording and when a report is FINAL.
"""

import re
import threading
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone
from io import StringIO
from pathlib import Path
from smtplib import (
    SMTPAuthenticationError,
    SMTPDataError,
    SMTPException,
    SMTPSenderRefused,
)
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
import yaml
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from instructors.models import InstructionReport
from instructors.spr_reminders import OVERDUE_URGENCY_EMOJI
from instructors.utils import (
    OVERDUE_SPR_NOTIFICATION_FRAGMENT,
    PENDING_SPR_NOTIFICATION_FRAGMENT,
    SPR_REMINDER_INTERVAL_DAYS,
    get_instructor_has_overdue_sprs,
    get_instructor_overdue_spr_count,
    get_overdue_sprs,
    get_spr_escalation_level,
    is_overdue_spr_notification_message,
)
from logsheet.models import Airfield, Flight, Logsheet
from members.models import Member
from notifications.models import Notification
from notifications.services import get_display_notifications
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_now, get_club_today

LATE_SEND = "instructors.management.commands.notify_late_sprs.send_mail"
PENDING_SEND = "instructors.management.commands.notify_pending_sprs.send_mail"
LATE_RENDER = "instructors.management.commands.notify_late_sprs.render_to_string"
PENDING_RENDER = "instructors.management.commands.notify_pending_sprs.render_to_string"
PENDING_LOOKUP = (
    "instructors.management.commands.notify_pending_sprs.get_pending_sprs_for_date"
)
REMINDER_LOGGER = "instructors.spr_reminders"
# An overdue reminder as versions before the consolidated notice wrote it.
EARLIER_OVERDUE_REMINDER = f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)"


@pytest.fixture(autouse=True)
def delivering_mail(settings):
    """Deliver to the in-memory outbox, whatever the developer's ``.env`` says."""
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.EMAIL_DEV_MODE = False
    settings.DEFAULT_FROM_EMAIL = "noreply@test.com"
    settings.SITE_URL = "https://test.manage2soar.com"
    mail.outbox.clear()


@pytest.fixture
def site_config(db):
    return SiteConfiguration.objects.create(
        club_name="Test Soaring Club",
        club_nickname="Test Club",
        domain_name="test.manage2soar.com",
        club_abbreviation="TSC",
    )


@pytest.fixture
def airfield(db):
    return Airfield.objects.create(identifier="TST", name="Test Field")


def make_member(username, email="", first_name=None):
    return Member.objects.create(
        username=username,
        first_name=first_name or username.capitalize(),
        last_name="Member",
        email=email,
        membership_status="Full Member",
    )


def make_member_with_stored_email(username, stored_email):
    """Create a member whose e-mail column holds exactly ``stored_email``.

    ``Member.save`` tidies the address, so a value such as spaces only has to
    be written past it to stand for a row that reached the table another way.
    """
    member = make_member(username)
    Member.objects.filter(pk=member.pk).update(email=stored_email)
    member.refresh_from_db()
    assert member.email == stored_email
    return member


@pytest.fixture
def instructor(db):
    return make_member("inst", "inst@example.com")


@pytest.fixture
def other_instructor(db):
    return make_member("other", "other@example.com")


@pytest.fixture
def student(db):
    return make_member("alice", "alice@example.com")


@pytest.fixture
def second_student(db):
    return make_member("bob", "bob@example.com")


def fly(airfield, instructor, student, days_ago, finalized=True, today=None):
    """Record an instruction flight ``days_ago`` days before ``today``."""
    log_date = (today or get_club_today()) - timedelta(days=days_ago)
    logsheet, _ = Logsheet.objects.get_or_create(
        log_date=log_date,
        airfield=airfield,
        defaults={"created_by": instructor, "finalized": finalized},
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=student,
        instructor=instructor,
        launch_time=time(10, 0),
        landing_time=time(10, 30),
        flight_type="dual",
    )
    return log_date


def reminders():
    """Reminder notifications of either command, for every member.

    Recording a flight or a report creates notifications of its own, so the
    tests count only these.
    """
    return Notification.objects.filter(message__contains="Student Progress Report")


def notices(member):
    return reminders().filter(user=member)


def notice_date(day):
    """Return ``day`` as the notice writes dates: "1 Dec 2026"."""
    return f"{day.day} {day:%b %Y}"


def shift_today(monkeypatch, days):
    """Make the overdue path see a club date ``days`` after the real one.

    Only the date moves: ``timezone.now()`` is left alone, so notifications
    keep their real creation times and the hold window is unaffected. Each
    call counts from the real date, so a second call replaces the first and
    does not add to it.
    """
    shifted = get_club_now() + timedelta(days=days)
    monkeypatch.setattr("siteconfig.timezone_utils.get_club_now", lambda: shifted)


class send_failing_on_first_call:
    """A ``send_mail`` stand-in whose first call raises ``error``.

    The first call, whoever it is for, so the instructors after it are known
    to have been reached only if the run carried on. ``failed_for`` holds
    the address of that first call.
    """

    def __init__(self, error):
        self.error = error
        self.failed_for = None

    def __call__(self, *args, **kwargs):
        from utils.email import send_mail as real_send_mail

        if self.failed_for is None:
            self.failed_for = kwargs["recipient_list"][0]
            raise self.error
        return real_send_mail(*args, **kwargs)


class render_failing_for_second_instructor:
    """A ``render_to_string`` stand-in that raises for the second instructor.

    Each instructor's e-mail takes two renders, so the third call is the
    second instructor's first. ``failed_for`` holds that instructor's name.
    """

    def __init__(self):
        self.calls = 0
        self.failed_for = None

    def __call__(self, template_name, context=None, *args, **kwargs):
        from django.template.loader import render_to_string

        self.calls += 1
        if self.calls == 3:
            self.failed_for = (context or {})["instructor_name"]
            raise RuntimeError("template is broken")
        return render_to_string(template_name, context, *args, **kwargs)


def output_of(*command):
    """Run a command and return what it printed."""
    out = StringIO()
    call_command(*command, stdout=out)
    return out.getvalue()


def log_lines(output):
    """Split a command's output into its log lines.

    The job base class writes to the stream it is given without a line
    ending, so the lines are told apart by the symbol each starts with.
    """
    return re.split(r"(?=ℹ️|✅|❌|⚠️|🔍|🚀)", output)


def assert_not_reminded_of_pending(member):
    """``member`` has the notice every run gives, and no pending reminder yet."""
    from instructors.models import SPRReminderObligation

    assert notices(member).count() == 1
    rows = SPRReminderObligation.objects.filter(instructor=member)
    assert rows.exists()
    assert not rows.exclude(raised_at=None, pending_emailed_at=None).exists()


def assert_only_first_send_was_lost(send, instructors):
    by_email = {member.email: member for member in instructors}
    lost = by_email.pop(send.failed_for)
    assert sorted(m.to[0] for m in mail.outbox) == sorted(by_email)
    # The in-app notice does not depend on the e-mail.
    for member in (lost, *by_email.values()):
        assert notices(member).count() == 1


# --------------------------------------------------------------------------
# notify_late_sprs
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_late_repeated_run_sends_nothing_more(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)

    call_command("notify_late_sprs")
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["inst@example.com"]
    assert notices(instructor).count() == 1

    call_command("notify_late_sprs")
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_repeated_run_after_notice_dismissed_sends_nothing_more(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notices(instructor).update(dismissed=True)

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_rerun_across_local_midnight_inside_hold_window_is_not_repeated(
    site_config, airfield, instructor, student, monkeypatch
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    # The local date moves on while the first reminder is minutes old: the
    # flight is 9 days old and still NOTICE, so nothing about it has changed.
    # (A run a real day later is outside the hold and does remind again.)
    shift_today(monkeypatch, 1)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_higher_escalation_level_is_not_suppressed(
    site_config, airfield, instructor, student, monkeypatch
):
    fly(airfield, instructor, student, days_ago=13)
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 1

    # 14 days old the next day: REMINDER, a new level.
    shift_today(monkeypatch, 1)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_newly_outstanding_report_is_not_suppressed(
    site_config, airfield, instructor, student, second_student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    assert "1 Overdue Report(s)" in mail.outbox[0].subject

    fly(airfield, instructor, second_student, days_ago=9)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    # The reminder stays one consolidated message per instructor.
    assert "2 Overdue Report(s)" in mail.outbox[1].subject
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_run_after_hold_window_reminds_again(
    site_config, airfield, instructor, student
):
    """The hold covers retries and reruns, not the next scheduled run."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(instructor, timedelta(hours=13))

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_resend_option_sends_again(site_config, airfield, instructor, student):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    call_command("notify_late_sprs", "--resend")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_legacy_notice_does_not_block_and_both_are_recognised(
    site_config, airfield, instructor, student
):
    """A text-based reminder holds nothing back and is retired."""
    log_date = fly(airfield, instructor, student, days_ago=8)
    legacy = Notification.objects.create(
        user=instructor,
        message=f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)",
        url="/instructors/",
        created_at=timezone.now() - timedelta(days=7),
    )

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    new = notices(instructor).exclude(pk=legacy.pk).get()
    assert NOTICE_FRAGMENT in new.message
    assert new.url == "/instructors/"
    assert new.dismissed is False
    legacy.refresh_from_db()
    assert legacy.dismissed is True

    # Completing the report retires the notice too.
    InstructionReport.objects.create(
        student=student,
        instructor=instructor,
        report_date=log_date,
        report_text="Done",
    )
    assert notices(instructor).filter(dismissed=False).count() == 0
    assert notices(instructor).filter(dismissed=True).count() == 2


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["", "   "])
def test_late_instructor_without_email_gets_in_app_notice_only(
    site_config, airfield, student, blank
):
    no_email = make_member_with_stored_email("noemail", blank)
    fly(airfield, no_email, student, days_ago=8)

    with patch(LATE_SEND) as send:
        call_command("notify_late_sprs")
        call_command("notify_late_sprs")

    send.assert_not_called()
    assert notices(no_email).count() == 1
    assert NOTICE_FRAGMENT in notices(no_email).get().message


@pytest.mark.django_db
def test_late_failed_send_is_retried_for_that_instructor_only(
    site_config, airfield, instructor, other_instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    fly(airfield, other_instructor, student, days_ago=8)

    from utils.email import send_mail as real_send_mail

    def refuse_first_instructor(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise SMTPException("mailbox unavailable")
        return real_send_mail(*args, **kwargs)

    with patch(LATE_SEND, side_effect=refuse_first_instructor):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_late_sprs")

    assert "Inst Member" in str(excinfo.value)
    # The other instructor was still reached; the refused one has the
    # notice and no e-mail on record.
    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert notices(instructor).count() == 1
    assert spr_state(instructor).last_emailed_at is None
    assert notices(other_instructor).count() == 1

    call_command("notify_late_sprs")

    assert sorted(m.to[0] for m in mail.outbox) == [
        "inst@example.com",
        "other@example.com",
    ]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_late_send_that_delivers_nothing_is_a_failure(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)

    with patch(LATE_SEND, return_value=0):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    assert notices(instructor).count() == 1
    assert spr_state(instructor).last_emailed_at is None


@pytest.mark.django_db
def test_late_completed_reports_are_left_out(
    site_config, airfield, instructor, other_instructor, student, second_student
):
    done_date = fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=9)
    other_date = fly(airfield, other_instructor, student, days_ago=10)
    for who, when in ((instructor, done_date), (other_instructor, other_date)):
        InstructionReport.objects.create(
            student=student, instructor=who, report_date=when, report_text="Done"
        )

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["inst@example.com"]
    assert "1 Overdue Report(s)" in mail.outbox[0].subject
    assert "Bob Member" in mail.outbox[0].body
    assert "Alice Member" not in mail.outbox[0].body
    assert notices(other_instructor).count() == 0


@pytest.mark.django_db
def test_late_instructors_are_tracked_separately(
    site_config, airfield, instructor, other_instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    # Same student, same day, same level: only the instructor differs.
    fly(airfield, other_instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    assert [m.to for m in mail.outbox] == [["inst@example.com"], ["other@example.com"]]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_late_dry_run_changes_nothing(site_config, airfield, instructor, student):
    fly(airfield, instructor, student, days_ago=8)

    with patch(LATE_SEND) as send:
        call_command("notify_late_sprs", "--dry-run")
        send.assert_not_called()
    assert reminders().count() == 0

    call_command("notify_late_sprs")
    before = list(reminders().values_list("pk", "created_at", "dismissed"))
    with patch(LATE_SEND) as send:
        call_command("notify_late_sprs", "--dry-run")
        call_command("notify_late_sprs", "--dry-run", "--resend")
        send.assert_not_called()

    assert len(mail.outbox) == 1
    assert list(reminders().values_list("pk", "created_at", "dismissed")) == before


@pytest.mark.django_db
def test_late_error_raised_while_sending_does_not_stop_the_other_instructors(
    site_config, airfield, instructor, other_instructor, student
):
    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        fly(airfield, who, student, days_ago=8)

    refused = send_failing_on_first_call(RuntimeError("address could not be parsed"))
    with patch(LATE_SEND, side_effect=refused):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    assert_only_first_send_was_lost(refused, [instructor, other_instructor, third])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "age, sent_again",
    [
        (timedelta(hours=11), False),
        (timedelta(hours=11, minutes=59), False),
        (timedelta(hours=12, minutes=1), True),
    ],
)
def test_late_hold_window_is_twelve_hours(
    site_config, airfield, instructor, student, age, sent_again
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(instructor, age)

    call_command("notify_late_sprs")

    assert len(mail.outbox) == (2 if sent_again else 1)
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_new_report_for_same_student_on_another_date_is_not_held_back(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    # Same student, same level; only the flight date differs.
    fly(airfield, instructor, student, days_ago=9)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert "2 Overdue Report(s)" in mail.outbox[1].subject
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_new_report_for_another_student_on_same_date_is_not_held_back(
    site_config, airfield, instructor, student, second_student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    # Same date, same level; only the student differs.
    fly(airfield, instructor, second_student, days_ago=8)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert "2 Overdue Report(s)" in mail.outbox[1].subject
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_late_dry_run_says_who_is_held_back_and_who_is_in_app_only(
    site_config, airfield, instructor, student
):
    no_email = make_member("noemail", "")
    third = make_member("third", "third@example.com")
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    fly(airfield, no_email, student, days_ago=8)
    fly(airfield, third, student, days_ago=8)

    lines = log_lines(output_of("notify_late_sprs", "--dry-run"))

    held = [line for line in lines if "Inst Member" in line]
    in_app = [line for line in lines if "Noemail Member" in line]
    emailed = [line for line in lines if "Third Member" in line]
    assert len(held) == len(in_app) == len(emailed) == 1
    assert "Would not notify Inst Member again" in held[0]
    assert "Would notify Noemail Member" in in_app[0]
    assert "in-app only" in in_app[0]
    assert "Would notify Third Member" in emailed[0]
    assert "in-app only" not in emailed[0]


@pytest.mark.django_db
def test_late_send_uses_the_address_without_surrounding_spaces(
    site_config, airfield, student
):
    spaced = make_member_with_stored_email("spaced", "  spaced@example.com ")
    fly(airfield, spaced, student, days_ago=8)

    call_command("notify_late_sprs")

    assert [m.to for m in mail.outbox] == [["spaced@example.com"]]
    assert notices(spaced).count() == 1


@pytest.mark.django_db
def test_late_failure_report_names_the_error_class_and_not_its_text(
    site_config, airfield, instructor, student, caplog
):
    fly(airfield, instructor, student, days_ago=8)
    out = StringIO()

    error = SMTPException("550 mailbox unavailable <inst@example.com>")
    with patch(LATE_SEND, side_effect=error), caplog.at_level("ERROR"):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_late_sprs", stdout=out)

    printed = out.getvalue() + str(excinfo.value)
    # The primary key ties the printed line to the logged one.
    assert (
        f"Failed to e-mail Inst Member (pk={instructor.pk}): SMTPException" in printed
    )
    assert "inst@example.com" not in printed
    assert "mailbox unavailable" not in printed
    logged = [r.getMessage() for r in caplog.records if r.name == REMINDER_LOGGER]
    assert logged == [
        f"SPR overdue reminder e-mail failed for instructor pk={instructor.pk}: "
        "SMTPException"
    ]
    assert all(r.exc_info is None for r in caplog.records)


@pytest.mark.django_db
def test_late_error_outside_the_send_is_reported_and_the_run_goes_on(
    site_config, airfield, instructor, other_instructor, student
):
    """One instructor's error is reported and the run fails at its end."""
    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        fly(airfield, who, student, days_ago=8)
    names = {
        m.email: m.full_display_name for m in (instructor, other_instructor, third)
    }

    refused = send_failing_on_first_call(SMTPException("mailbox unavailable"))
    render = render_failing_for_second_instructor()
    out = StringIO()
    with patch(LATE_SEND, side_effect=refused), patch(LATE_RENDER, side_effect=render):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_late_sprs", stdout=out)

    # The first instructor's send failed, the second's e-mail could not be
    # built and the third was still reminded. Each has the notice from the
    # start of the run.
    assert len(mail.outbox) == 1
    assert reminders().count() == 3
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert render.failed_for and render.failed_for in report[0]
    assert "their reminder may not have been sent or recorded" in report[0]
    assert f"not accepted for: {names[refused.failed_for]};" in str(excinfo.value)
    assert "1 instructor(s) could not be reminded" in str(excinfo.value)
    assert "template is broken" not in out.getvalue() + str(excinfo.value)


# --------------------------------------------------------------------------
# notify_pending_sprs
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_pending_repeated_run_sends_nothing_more(
    site_config, airfield, instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]

    call_command(*args)
    call_command(*args)
    call_command("notify_pending_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1
    message = notices(instructor).get().message
    assert NOTICE_FRAGMENT in message
    assert notice_date(flight_date) in message


@pytest.mark.django_db
def test_pending_another_flying_day_is_not_suppressed(
    site_config, airfield, instructor, student
):
    older = fly(airfield, instructor, student, days_ago=4)
    newer = fly(airfield, instructor, student, days_ago=2)

    call_command("notify_pending_sprs", f"--flight-date={older.isoformat()}")
    call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_pending_resend_option_sends_again(site_config, airfield, instructor, student):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]
    call_command(*args)

    call_command(*args, "--resend")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["", "   "])
def test_pending_instructor_without_email_gets_in_app_notice_only(
    site_config, airfield, student, blank
):
    no_email = make_member_with_stored_email("noemail", blank)
    flight_date = fly(airfield, no_email, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]

    with patch(PENDING_SEND) as send:
        call_command(*args)
        call_command(*args)

    send.assert_not_called()
    assert notices(no_email).count() == 1
    message = notices(no_email).get().message
    assert NOTICE_FRAGMENT in message
    assert notice_date(flight_date) in message


@pytest.mark.django_db
def test_pending_default_run_reaches_instructor_without_email(
    site_config, airfield, student
):
    """Without a date the job still picks a day whose instructor has no e-mail."""
    no_email = make_member("noemail", "")
    flight_date = fly(airfield, no_email, student, days_ago=2)

    with patch(PENDING_SEND) as send:
        call_command("notify_pending_sprs")
        call_command("notify_pending_sprs")

    send.assert_not_called()
    assert notices(no_email).count() == 1
    assert notice_date(flight_date) in notices(no_email).get().message


@pytest.mark.django_db
def test_pending_failed_send_is_retried_for_that_instructor_only(
    site_config, airfield, instructor, other_instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=2)

    from utils.email import send_mail as real_send_mail

    def refuse_first_instructor(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise SMTPException("mailbox unavailable")
        return real_send_mail(*args, **kwargs)

    with patch(PENDING_SEND, side_effect=refuse_first_instructor):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")

    assert "Inst Member" in str(excinfo.value)
    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert notices(instructor).count() == 1
    assert obligations(instructor).get().pending_emailed_at is None
    assert notices(other_instructor).count() == 1

    # The retry finds the same day again and sends only what is missing.
    call_command("notify_pending_sprs")

    assert sorted(m.to[0] for m in mail.outbox) == [
        "inst@example.com",
        "other@example.com",
    ]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1
    assert flight_date.strftime("%B %d, %Y") in mail.outbox[1].subject


@pytest.mark.django_db
def test_pending_send_that_delivers_nothing_is_a_failure(
    site_config, airfield, instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)

    with patch(PENDING_SEND, return_value=0):
        with pytest.raises(CommandError):
            call_command(
                "notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"
            )

    assert notices(instructor).count() == 1
    assert obligations(instructor).get().pending_emailed_at is None


@pytest.mark.django_db
def test_pending_completed_reports_are_left_out(
    site_config, airfield, instructor, other_instructor, student, second_student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, instructor, second_student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=2)
    for who in (instructor, other_instructor):
        InstructionReport.objects.create(
            student=student, instructor=who, report_date=flight_date, report_text="Done"
        )

    call_command("notify_pending_sprs", f"--flight-date={flight_date.isoformat()}")

    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["inst@example.com"]
    assert "1 Pending Report(s)" in mail.outbox[0].subject
    assert "Bob Member" in mail.outbox[0].body
    assert "Alice Member" not in mail.outbox[0].body
    assert notices(other_instructor).count() == 0


@pytest.mark.django_db
def test_pending_instructors_are_tracked_separately(
    site_config, airfield, instructor, other_instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]
    call_command(*args)

    fly(airfield, other_instructor, student, days_ago=2)
    call_command(*args)

    assert [m.to for m in mail.outbox] == [["inst@example.com"], ["other@example.com"]]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_pending_dry_run_changes_nothing(site_config, airfield, instructor, student):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]

    with patch(PENDING_SEND) as send:
        call_command(*args, "--dry-run")
        call_command("notify_pending_sprs", "--dry-run")
        send.assert_not_called()
    assert reminders().count() == 0

    call_command(*args)
    before = list(reminders().values_list("pk", "created_at", "dismissed"))
    with patch(PENDING_SEND) as send:
        call_command(*args, "--dry-run")
        call_command(*args, "--dry-run", "--resend")
        send.assert_not_called()

    assert len(mail.outbox) == 1
    assert list(reminders().values_list("pk", "created_at", "dismissed")) == before


@pytest.mark.django_db
def test_pending_error_raised_while_sending_does_not_stop_the_other_instructors(
    site_config, airfield, instructor, other_instructor, student
):
    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        flight_date = fly(airfield, who, student, days_ago=2)

    refused = send_failing_on_first_call(RuntimeError("address could not be parsed"))
    with patch(PENDING_SEND, side_effect=refused):
        with pytest.raises(CommandError):
            call_command(
                "notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"
            )

    assert_only_first_send_was_lost(refused, [instructor, other_instructor, third])


def refuse(address):
    """Return a ``send_mail`` stand-in that never accepts mail for ``address``."""
    from utils.email import send_mail as real_send_mail

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == [address]:
            raise SMTPException("mailbox unavailable")
        return real_send_mail(*args, **kwargs)

    return send


@pytest.mark.django_db
def test_pending_failed_send_for_one_day_does_not_hold_another_days_back(
    site_config, airfield, instructor, other_instructor, student
):
    """The other day's instructor is e-mailed in the same run, and once."""
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")

        assert "Inst Member" in str(excinfo.value)
        assert newer.isoformat() in str(excinfo.value)
        assert [m.to for m in mail.outbox] == [["other@example.com"]]
        assert older.strftime("%B %d, %Y") in mail.outbox[0].subject
        assert notices(instructor).count() == 1
        assert notices(other_instructor).count() == 1

        # Still refused on the next run: the older day is not reminded twice,
        # and the failure is reported again.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_pending_instructor_with_several_days_gets_one_email_listing_them_all(
    site_config, airfield, instructor, student, second_student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, instructor, student, days_ago=4)
    fly(airfield, instructor, second_student, days_ago=4)

    printed = output_of("notify_pending_sprs")

    (message,) = mail.outbox
    assert message.subject == (
        "Student Progress Report Reminder - 3 Pending Report(s) from 2 Flying Days"
    )
    html = str(message.alternatives[0][0])
    for body in (str(message.body), html):
        # A section to each day, the older first.
        first, second = (
            body.index(day.strftime("%A, %B %d, %Y")) for day in (older, newer)
        )
        assert first < second
        assert "still to complete from" in body and "2 flying days" in body
        for who, day in (
            (student, newer),
            (student, older),
            (second_student, older),
        ):
            url = reverse("instructors:fill_instruction_report", args=[who.pk, day])
            assert body.count(url) == 1
            assert (first < body.index(url) < second) == (day == older)
    assert (
        f"Notified Inst Member about 3 pending SPR(s) from {older}, {newer}" in printed
    )
    assert (
        f"Found 3 pending SPR(s) for 1 instructor(s), from {older}, {newer}" in printed
    )
    assert "a section to each flying day" in html
    assert "for the day" not in html
    assert notices(instructor).count() == 1
    rows = obligations(instructor)
    assert rows.count() == 3
    assert not rows.filter(pending_emailed_at=None).exists()

    # Nothing is left for the next run.
    call_command("notify_pending_sprs")
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_pending_email_for_one_day_reads_as_it_did_before(
    site_config, airfield, instructor, student
):
    day = fly(airfield, instructor, student, days_ago=2)

    call_command("notify_pending_sprs")

    (message,) = mail.outbox
    assert message.subject == (
        "Student Progress Report Reminder - 1 Pending Report(s) from "
        + day.strftime("%B %d, %Y")
    )
    spelled = day.strftime("%A, %B %d, %Y")
    assert f"still to complete from {spelled}." in message.body
    assert "into a single message for the day." in message.body
    assert "flying day" not in message.body
    assert "into a single message for the day." in str(message.alternatives[0][0])
    # The date heads the message and is not repeated above the one section.
    assert message.body.count(spelled) == 2
    assert str(message.alternatives[0][0]).count(spelled) == 2


@pytest.mark.django_db
def test_pending_email_leaves_out_a_day_already_reminded_about(
    site_config, airfield, instructor, student, second_student
):
    older = fly(airfield, instructor, student, days_ago=4)
    call_command("notify_pending_sprs")
    newer = fly(airfield, instructor, second_student, days_ago=2)

    call_command("notify_pending_sprs")

    assert len(mail.outbox) == 2
    message = mail.outbox[1]
    assert newer.strftime("%B %d, %Y") in message.subject
    assert older.strftime("%A, %B %d, %Y") not in message.body
    assert reverse(
        "instructors:fill_instruction_report", args=[student.pk, older]
    ) not in (message.body)


@pytest.mark.django_db
def test_pending_retry_lists_the_failed_day_with_a_new_one_and_names_both_on_failure(
    site_config, airfield, instructor, student, second_student, caplog
):
    older = fly(airfield, instructor, student, days_ago=4)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        newer = fly(airfield, instructor, second_student, days_ago=2)
        with caplog.at_level("ERROR", logger=REMINDER_LOGGER):
            with pytest.raises(CommandError) as failure:
                call_command("notify_pending_sprs")

    assert f"Inst Member ({older}, {newer})" in str(failure.value)
    assert f"(flight dates {older}, {newer})" in caplog.records[-1].getMessage()

    call_command("notify_pending_sprs")

    (message,) = mail.outbox
    assert "2 Pending Report(s) from 2 Flying Days" in message.subject
    assert not obligations(instructor).filter(pending_emailed_at=None).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("days_ago", [7, 25, 30])
def test_pending_default_run_takes_an_old_day_nobody_was_emailed_about(
    site_config, airfield, instructor, student, second_student, days_ago
):
    """A logsheet finalized late, or days missed while the job was down: the
    day is caught up with the recent ones, in the one e-mail."""
    old = fly(airfield, instructor, student, days_ago=days_ago)
    recent = fly(airfield, instructor, second_student, days_ago=2)

    printed = output_of("notify_pending_sprs")

    (message,) = mail.outbox
    assert "2 Pending Report(s) from 2 Flying Days" in message.subject
    assert f"about 2 pending SPR(s) from {old}, {recent}" in printed
    assert not obligations(instructor).filter(pending_emailed_at=None).exists()


@pytest.mark.django_db
def test_pending_run_leaves_out_a_day_already_emailed_about_as_overdue(
    site_config, airfield, instructor, student, second_student
):
    """The overdue e-mail counts as that day's e-mail."""
    old = fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 1

    assert "has an instructor still to remind" in output_of("notify_pending_sprs")
    assert len(mail.outbox) == 1

    recent = fly(airfield, instructor, second_student, days_ago=2)
    lines = log_lines(output_of("notify_pending_sprs", "--dry-run"))
    call_command("notify_pending_sprs")

    assert len(mail.outbox) == 2
    message = mail.outbox[1]
    assert recent.strftime("%B %d, %Y") in message.subject
    assert old.strftime("%A, %B %d, %Y") not in message.body
    # The dry run names the day left out as well as the one it would send.
    assert any(
        f"Would not notify Inst Member again: already reminded about {old}" in line
        for line in lines
    )
    assert any(
        f"Would notify Inst Member about 1 pending SPR(s) from {recent}" in line
        for line in lines
    )
    assert any(
        f"Found 1 pending SPR(s) for 1 instructor(s), from {recent}" in line
        for line in lines
    )

    # Asked for by date, it is reported as already reminded about.
    printed = output_of("notify_pending_sprs", f"--flight-date={old.isoformat()}")
    assert "Skipping duplicate pending SPR reminder for Inst Member" in printed
    assert len(mail.outbox) == 2


@pytest.mark.django_db
def test_pending_default_run_takes_no_day_outside_max_days(
    site_config, airfield, instructor, other_instructor, student
):
    fly(airfield, instructor, student, days_ago=3)
    fly(airfield, other_instructor, student, days_ago=4)

    printed = output_of("notify_pending_sprs", "--max-days=3")

    assert [m.to for m in mail.outbox] == [["inst@example.com"]]
    assert "Found 1 pending SPR(s) for 1 instructor(s)" in printed
    assert "No finalized flying day in the last 0 days" in output_of(
        "notify_pending_sprs", "--max-days=0"
    )


@pytest.mark.django_db
def test_pending_new_day_raises_the_notice_again_beside_a_day_whose_send_failed(
    site_config, airfield, instructor, student, second_student
):
    """One new day among those listed is a new occasion for all of them."""
    fly(airfield, instructor, student, days_ago=4)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        notices(instructor).update(dismissed=True)

        # No new day: the failed e-mail is tried again, and the notice the
        # member dismissed stays dismissed.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert not notices(instructor).filter(dismissed=False).exists()

        fly(airfield, instructor, second_student, days_ago=2)
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")

    assert notices(instructor).filter(dismissed=False).count() == 1
    assert not obligations(instructor).filter(raised_at=None).exists()


@pytest.mark.django_db
def test_pending_reminder_is_due_for_another_day_beside_one_with_a_text_based_reminder(
    site_config, airfield, instructor, student, second_student
):
    from instructors.spr_reminders import PENDING, spr_reminder_due

    reminded = fly(airfield, instructor, student, days_ago=4)
    other = fly(airfield, instructor, second_student, days_ago=2)
    Notification.objects.create(
        user=instructor,
        message=(
            f"You have 1 {PENDING_SPR_NOTIFICATION_FRAGMENT}(s) "
            f"from {reminded.isoformat()}."
        ),
        url="/instructors/",
    )

    assert not spr_reminder_due(PENDING, instructor, {(student.pk, reminded): None})
    assert spr_reminder_due(
        PENDING,
        instructor,
        {(student.pk, reminded): None, (second_student.pk, other): None},
    )

    # The command lists the other day alone.
    call_command("notify_pending_sprs")
    (message,) = mail.outbox
    assert other.strftime("%B %d, %Y") in message.subject


@pytest.mark.django_db
@pytest.mark.parametrize("emailed", ["older", "newer"])
@pytest.mark.parametrize("address", ["inst@example.com", ""])
def test_pending_reminder_is_judged_one_flight_date_at_a_time(
    site_config, airfield, instructor, student, second_student, emailed, address
):
    """Due for the day not yet reminded about, whichever of the two it is."""
    from instructors.spr_reminders import PENDING, spr_reminder_due

    write_past_save(instructor, email=address)
    days = {
        "older": (student.pk, fly(airfield, instructor, student, days_ago=4)),
        "newer": (
            second_student.pk,
            fly(airfield, instructor, second_student, days_ago=2),
        ),
    }
    done = days.pop(emailed)
    (other,) = days.values()
    call_command("notify_pending_sprs", f"--flight-date={done[1].isoformat()}")

    assert not spr_reminder_due(PENDING, instructor, {done: None})
    assert spr_reminder_due(PENDING, instructor, {other: None})
    assert spr_reminder_due(PENDING, instructor, {done: None, other: None})

    call_command("notify_pending_sprs")
    assert not spr_reminder_due(PENDING, instructor, {done: None, other: None})


@pytest.mark.django_db
def test_pending_default_run_takes_no_flight_of_today(
    site_config, airfield, instructor, student
):
    """The day is not over: its reports are not yet pending."""
    fly(airfield, instructor, student, days_ago=0)

    assert "has an instructor still to remind" in output_of("notify_pending_sprs")
    assert mail.outbox == []


@pytest.mark.django_db
def test_pending_report_added_to_a_day_emailed_about_as_overdue_brings_no_email(
    site_config, airfield, instructor, student, second_student
):
    """It joins the notice, as one added to a day e-mailed about as pending."""
    old = fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 1

    fly(airfield, instructor, second_student, days_ago=8)
    assert "has an instructor still to remind" in output_of("notify_pending_sprs")

    assert len(mail.outbox) == 1
    assert notice_date(old) in notices(instructor).get().message
    assert obligations(instructor).count() == 2


@pytest.mark.django_db
def test_pending_dry_run_counts_and_names_only_what_it_leaves_out_or_would_send(
    site_config, airfield, instructor, other_instructor, student, second_student
):
    """An instructor with nothing due is not counted, a day still due not left out."""
    old = fly(airfield, instructor, student, days_ago=4)
    fly(airfield, other_instructor, student, days_ago=4)
    call_command("notify_pending_sprs")
    recent = fly(airfield, instructor, second_student, days_ago=2)

    lines = log_lines(output_of("notify_pending_sprs", "--dry-run"))

    (again,) = [line for line in lines if "Would not notify Inst Member" in line]
    assert str(old) in again and str(recent) not in again
    assert any("for 1 instructor(s)" in line for line in lines if "Found" in line)


@pytest.mark.django_db
def test_pending_plain_text_email_does_not_escape_names_as_html(
    site_config, airfield, instructor
):
    apostrophe = make_member("obrien", "obrien@example.com")
    apostrophe.last_name = "O'Brien & Sons"
    apostrophe.save()
    fly(airfield, instructor, apostrophe, days_ago=2)

    call_command("notify_pending_sprs")

    (message,) = mail.outbox
    assert "O'Brien & Sons" in str(message.body)
    assert "&#x27;" not in str(message.body) and "&amp;" not in str(message.body)
    html = str(message.alternatives[0][0])
    assert "O&#x27;Brien &amp; Sons" in html


@pytest.mark.django_db
def test_pending_instructor_without_an_address_has_every_day_raised_in_one_notice(
    site_config, airfield, student, second_student
):
    no_email = make_member("noemail", "")
    fly(airfield, no_email, student, days_ago=2)
    fly(airfield, no_email, second_student, days_ago=4)

    printed = output_of("notify_pending_sprs")

    assert mail.outbox == []
    assert "Notified Noemail Member about 2 pending SPR(s) from " in printed
    assert "in-app only (no e-mail address)" in printed
    assert notices(no_email).count() == 1
    assert not obligations(no_email).filter(raised_at=None).exists()
    # Raised once: the next run has nobody left to remind.
    assert "has an instructor still to remind" in output_of("notify_pending_sprs")
    assert notices(no_email).count() == 1


@pytest.mark.django_db
def test_pending_email_marks_only_the_reports_it_listed(
    site_config, airfield, instructor, student, second_student
):
    """A student listed for one day is not marked for another day's report."""
    from instructors.spr_reminders import PENDING, deliver_spr_reminder

    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, instructor, second_student, days_ago=4)
    fly(airfield, instructor, student, days_ago=4)

    deliver_spr_reminder(
        kind=PENDING,
        instructor=instructor,
        reports={(student.pk, newer): None, (second_student.pk, older): None},
        send_email=lambda address: 1,
    )

    marked = {
        (row.student_id, row.flight_date): row.pending_emailed_at is not None
        for row in obligations(instructor)
    }
    assert marked == {
        (student.pk, newer): True,
        (second_student.pk, older): True,
        (student.pk, older): False,
    }


@pytest.mark.django_db
def test_pending_default_run_reminds_for_every_day_in_one_run(
    site_config, airfield, instructor, other_instructor, student
):
    """A failed send for one day's instructor keeps nobody else waiting."""
    third = make_member("third", "third@example.com")
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, third, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")) as send:
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")
        assert send.call_count == 3

        # The next run retries the failed send alone.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert send.call_count == 4

    assert f"Inst Member ({newer})" in str(excinfo.value)
    assert sorted(m.to for m in mail.outbox) == [
        ["other@example.com"],
        ["third@example.com"],
    ]
    for member in (instructor, third, other_instructor):
        assert notices(member).count() == 1


@pytest.mark.django_db
def test_pending_resend_without_a_date_repeats_every_days_reminders(
    site_config, airfield, instructor, other_instructor, student
):
    """Reminded or not, on whichever day: everybody with a report pending."""
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)
    call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")
    assert [m.to for m in mail.outbox] == [["inst@example.com"]]

    call_command("notify_pending_sprs", "--resend")
    call_command("notify_pending_sprs", "--resend")

    assert sorted(m.to[0] for m in mail.outbox) == (
        ["inst@example.com"] * 3 + ["other@example.com"] * 2
    )
    assert notices(instructor).filter(dismissed=False).count() == 1
    assert notices(other_instructor).filter(dismissed=False).count() == 1


@pytest.mark.django_db
def test_pending_explicit_date_run_handles_that_date_alone(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")

    assert mail.outbox == []
    assert notices(instructor).count() == 1
    assert_not_reminded_of_pending(other_instructor)


@pytest.mark.django_db
def test_pending_every_day_failing_is_reported_in_full_and_recovers_in_one_run(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")

    assert f"Inst Member ({newer})" in str(excinfo.value)
    assert f"Other Member ({older})" in str(excinfo.value)
    assert reminders().count() == 2

    # With mail working again one run reaches both days.
    call_command("notify_pending_sprs")

    assert sorted(m.to for m in mail.outbox) == [
        ["inst@example.com"],
        ["other@example.com"],
    ]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 1
    assert obligations(other_instructor).get().pending_emailed_at is not None


@pytest.mark.django_db
def test_pending_run_counts_an_in_app_only_reminder_and_goes_on_to_the_others(
    site_config, airfield, instructor, other_instructor, student
):
    no_email = make_member("noemail", "")
    fly(airfield, instructor, student, days_ago=2)
    fly(airfield, no_email, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)
    out = StringIO()

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs", stdout=out)

    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert notices(no_email).count() == 1
    assert notices(instructor).count() == 1
    assert "Sent pending SPR reminders to 2 instructor(s)" in out.getvalue()


@pytest.mark.django_db
def test_pending_run_with_nobody_left_to_remind_says_so(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")

    printed = output_of("notify_pending_sprs")

    assert "has an instructor still to remind" in printed
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_pending_dry_run_says_who_is_held_back_and_who_is_in_app_only(
    site_config, airfield, instructor, student
):
    no_email = make_member("noemail", "")
    third = make_member("third", "third@example.com")
    flight_date = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    fly(airfield, no_email, student, days_ago=2)
    fly(airfield, third, student, days_ago=2)

    lines = log_lines(output_of("notify_pending_sprs", "--dry-run"))

    held = [line for line in lines if "Inst Member" in line]
    in_app = [line for line in lines if "Noemail Member" in line]
    emailed = [line for line in lines if "Third Member" in line]
    assert len(held) == len(in_app) == len(emailed) == 1
    assert "Would not notify Inst Member again" in held[0]
    assert flight_date.isoformat() in held[0]
    assert "Would notify Noemail Member" in in_app[0]
    assert "in-app only" in in_app[0]
    assert "Would notify Third Member" in emailed[0]
    assert "in-app only" not in emailed[0]


@pytest.mark.django_db
def test_pending_send_uses_the_address_without_surrounding_spaces(
    site_config, airfield, student
):
    spaced = make_member_with_stored_email("spaced", "  spaced@example.com ")
    fly(airfield, spaced, student, days_ago=2)

    call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["spaced@example.com"]]
    assert notices(spaced).count() == 1


@pytest.mark.django_db
def test_pending_failure_report_names_the_error_class_and_not_its_text(
    site_config, airfield, instructor, student, caplog
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    out = StringIO()

    error = SMTPException("550 mailbox unavailable <inst@example.com>")
    with patch(PENDING_SEND, side_effect=error), caplog.at_level("ERROR"):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs", stdout=out)

    printed = out.getvalue() + str(excinfo.value)
    # The primary key ties the printed line to the logged one.
    assert (
        f"Failed to e-mail Inst Member (pk={instructor.pk}): SMTPException" in printed
    )
    assert "inst@example.com" not in printed
    assert "mailbox unavailable" not in printed
    logged = [r.getMessage() for r in caplog.records if r.name == REMINDER_LOGGER]
    assert logged == [
        f"SPR pending reminder e-mail failed for instructor pk={instructor.pk} "
        f"(flight date {flight_date}): SMTPException"
    ]
    assert all(r.exc_info is None for r in caplog.records)


@pytest.mark.django_db
def test_pending_error_outside_the_send_is_reported_and_the_run_goes_on(
    site_config, airfield, instructor, other_instructor, student
):
    """One instructor's error is reported and the run fails at its end."""
    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        flight_date = fly(airfield, who, student, days_ago=2)
    names = {
        m.email: m.full_display_name for m in (instructor, other_instructor, third)
    }

    refused = send_failing_on_first_call(SMTPException("mailbox unavailable"))
    render = render_failing_for_second_instructor()
    out = StringIO()
    with (
        patch(PENDING_SEND, side_effect=refused),
        patch(PENDING_RENDER, side_effect=render),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs", stdout=out)

    assert len(mail.outbox) == 1
    assert reminders().count() == 3
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert render.failed_for and render.failed_for in report[0]
    assert f"about {flight_date}" in report[0]
    assert "their reminder may not have been sent or recorded" in report[0]
    assert f"not accepted for: {names[refused.failed_for]} ({flight_date})." in str(
        excinfo.value
    )
    assert "1 instructor(s) could not be reminded" in str(excinfo.value)
    assert "template is broken" not in out.getvalue() + str(excinfo.value)


@pytest.mark.django_db
def test_pending_error_for_a_later_instructor_is_reported_with_the_earlier_failures(
    site_config, airfield, instructor, other_instructor, student
):
    """A send refused for one instructor is still named when the next errs."""
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    # The first instructor's send is refused; the run goes on to the second,
    # for whom building the e-mail fails.
    render = render_failing_for_second_instructor()
    out = StringIO()
    with (
        patch(PENDING_SEND, side_effect=refuse("inst@example.com")),
        patch(PENDING_RENDER, side_effect=render),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs", stdout=out)

    assert render.failed_for == "Other Member"
    assert mail.outbox == []
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert "while reminding Other Member" in report[0]
    assert f"about {older}" in report[0]
    assert str(excinfo.value).count(f"Inst Member ({newer})") == 1
    assert "Other Member" not in str(excinfo.value)
    assert "1 instructor(s) could not be reminded" in str(excinfo.value)


@pytest.mark.django_db
def test_pending_error_while_looking_up_a_date_ends_the_run_before_any_email(
    site_config, airfield, instructor, other_instructor, student
):
    """Every date is looked up before the first send, so no e-mail goes out."""
    fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    from instructors.utils import get_pending_sprs_for_date

    lookups = []

    def lookup_failing_on_second_date(flight_date, *args, **kwargs):
        lookups.append(flight_date)
        if len(lookups) == 2:
            raise RuntimeError("database went away")
        return get_pending_sprs_for_date(flight_date, *args, **kwargs)

    out = StringIO()
    with (
        patch(PENDING_SEND) as send,
        patch(PENDING_LOOKUP, side_effect=lookup_failing_on_second_date),
    ):
        with pytest.raises(RuntimeError, match="database went away"):
            call_command("notify_pending_sprs", stdout=out)
        assert send.call_count == 0

    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert (
        f"Stopped by RuntimeError while looking up the pending SPRs of {older}. "
        "No e-mail has been sent in this run" in report[0]
    )
    # The notices were brought up to date before the dates were looked up.
    assert_not_reminded_of_pending(instructor)
    assert_not_reminded_of_pending(other_instructor)


# --------------------------------------------------------------------------
# Overlapping runs
# --------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "command, days_ago, send_path, held_back_line",
    [
        ("notify_late_sprs", 8, LATE_SEND, "already had this reminder"),
        ("notify_pending_sprs", 2, PENDING_SEND, "Skipping duplicate pending SPR"),
    ],
)
def test_overlapping_runs_send_one_reminder(
    site_config,
    airfield,
    instructor,
    student,
    command,
    days_ago,
    send_path,
    held_back_line,
):
    """A second run that starts while the first is sending does not duplicate."""
    fly(airfield, instructor, student, days_ago=days_ago)

    from utils.email import send_mail as real_send_mail

    second_output = StringIO()
    state = {}

    def second_run():
        try:
            call_command(command, "--force", stdout=second_output)
        finally:
            connection.close()

    def start_second_run_then_send(*args, **kwargs):
        if "thread" not in state:
            state["thread"] = threading.Thread(target=second_run)
            state["thread"].start()
            # Give the other run time to reach the same instructor.
            state["thread"].join(timeout=2)
            state["waiting_while_first_sends"] = state["thread"].is_alive()
        return real_send_mail(*args, **kwargs)

    with patch(send_path, side_effect=start_second_run_then_send):
        call_command(command, "--force")
    state["thread"].join(timeout=30)

    assert not state["thread"].is_alive()
    # The second run had to wait for the first, and then held its reminder
    # back; without both, one e-mail could be a coincidence of timing.
    assert state["waiting_while_first_sends"]
    assert held_back_line in second_output.getvalue()
    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1


# --------------------------------------------------------------------------
# Look-back boundary of notify_late_sprs
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "days_ago, options, expected_subject_prefix",
    [
        (6, [], None),
        (7, [], "Student Progress Report Reminder"),
        (23, [], "Student Progress Report Reminder"),
        (24, [], "FINAL NOTICE: "),
        (29, [], "FINAL NOTICE: "),
        (30, [], "FINAL NOTICE: "),
        (31, [], None),
        (31, ["--max-days=45"], "URGENT: "),
        (38, ["--max-days=45"], "URGENT: "),
        (39, ["--max-days=45"], "FINAL NOTICE: "),
        (45, ["--max-days=45"], "FINAL NOTICE: "),
        (46, ["--max-days=45"], None),
        (25, ["--max-days=20"], None),
        (13, ["--max-days=20"], "Student Progress Report Reminder"),
        (14, ["--max-days=20"], "FINAL NOTICE: "),
        (20, ["--max-days=20"], "FINAL NOTICE: "),
        (7, ["--max-days=7"], "FINAL NOTICE: "),
        (8, ["--max-days=7"], None),
    ],
)
def test_late_lookback_boundary(
    site_config,
    airfield,
    instructor,
    student,
    days_ago,
    options,
    expected_subject_prefix,
):
    fly(airfield, instructor, student, days_ago=days_ago)

    call_command("notify_late_sprs", *options)

    if expected_subject_prefix is None:
        assert mail.outbox == []
        # Not overdue. Inside the look-back the report is still in the
        # notice every run writes for a report that is in none, as a
        # pending one; outside it there is no notice.
        assert not any("7 or more days" in n.message for n in notices(instructor))
    else:
        assert len(mail.outbox) == 1
        assert mail.outbox[0].subject.startswith(expected_subject_prefix)
        assert notices(instructor).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("max_days", [6, 0, -5])
def test_late_look_back_below_seven_days_is_refused(
    site_config, airfield, instructor, student, max_days
):
    """No report is overdue before 7 days, so such a run could find nothing.

    It is refused before the run looks anything up or refreshes any notice.
    """
    fly(airfield, instructor, student, days_ago=8)
    command = "instructors.management.commands.notify_late_sprs"

    with (
        patch(f"{command}.update_spr_notices_for_run") as refresh,
        patch(f"{command}.get_overdue_sprs") as lookup,
        patch(f"{command}.get_club_today") as club_today,
    ):
        with pytest.raises(
            CommandError, match="--max-days must be 7 or more"
        ) as raised:
            output_of("notify_late_sprs", f"--max-days={max_days}")

    refresh.assert_not_called()
    lookup.assert_not_called()
    club_today.assert_not_called()
    assert "no report younger than 7 days is overdue" in str(raised.value)
    assert mail.outbox == []
    assert notices(instructor).count() == 0


# --------------------------------------------------------------------------
# The overdue path reads the club's date, not the server's
# --------------------------------------------------------------------------

# The server's zone (settings.TIME_ZONE) is America/New_York. At each instant
# below the club's calendar date differs from the server's by one day.
CLUB_AHEAD = ("Pacific/Auckland", datetime(2026, 6, 15, 2, 0, tzinfo=dt_timezone.utc))
CLUB_BEHIND = ("Pacific/Honolulu", datetime(2026, 6, 15, 6, 0, tzinfo=dt_timezone.utc))

# (club zone and instant, flight date, whether the flight is overdue)
CLUB_DATE_CASES = [
    # Club date 15 June, server date 14 June: seven days old for the club
    # only, and 30 days old for the server only.
    pytest.param(CLUB_AHEAD, date(2026, 6, 8), True, id="ahead-7-days-for-club"),
    pytest.param(CLUB_AHEAD, date(2026, 5, 15), False, id="ahead-31-days-for-club"),
    # Club date 14 June, server date 15 June: the reverse.
    pytest.param(CLUB_BEHIND, date(2026, 6, 8), False, id="behind-6-days-for-club"),
    pytest.param(CLUB_BEHIND, date(2026, 5, 15), True, id="behind-30-days-for-club"),
]


def at_club_instant(monkeypatch, site_config, zone_and_instant):
    """Freeze the clock and set the club's zone; return the club's date."""
    zone, instant = zone_and_instant
    site_config.club_timezone = zone
    site_config.save()
    monkeypatch.setattr(timezone, "now", lambda: instant)
    club_date = instant.astimezone(ZoneInfo(zone)).date()
    assert club_date != timezone.localdate()
    return club_date


@pytest.mark.django_db
@pytest.mark.parametrize("zone_and_instant, flight_date, overdue", CLUB_DATE_CASES)
def test_late_command_decides_overdue_by_the_club_date(
    site_config,
    airfield,
    instructor,
    student,
    monkeypatch,
    zone_and_instant,
    flight_date,
    overdue,
):
    club_date = at_club_instant(monkeypatch, site_config, zone_and_instant)
    fly(airfield, instructor, student, days_ago=0, today=flight_date)

    call_command("notify_late_sprs")

    assert len(mail.outbox) == (1 if overdue else 0)
    # Either way the report is in the notice; only an overdue one is
    # described as outstanding for 7 or more days.
    assert any("7 or more days" in n.message for n in notices(instructor)) is overdue
    if overdue:
        age = (club_date - flight_date).days
        assert f"({age} days ago)" in mail.outbox[0].body


@pytest.mark.django_db
@pytest.mark.parametrize("zone_and_instant, flight_date, overdue", CLUB_DATE_CASES)
def test_overdue_helpers_default_to_the_club_date(
    site_config,
    airfield,
    instructor,
    student,
    monkeypatch,
    zone_and_instant,
    flight_date,
    overdue,
):
    at_club_instant(monkeypatch, site_config, zone_and_instant)
    fly(airfield, instructor, student, days_ago=0, today=flight_date)

    assert bool(get_overdue_sprs()) is overdue
    assert get_instructor_has_overdue_sprs(instructor) is overdue
    assert get_instructor_overdue_spr_count(instructor) == (1 if overdue else 0)


@pytest.mark.django_db
@pytest.mark.parametrize("zone_and_instant, flight_date, overdue", CLUB_DATE_CASES)
def test_overdue_reminder_is_displayed_by_the_club_date(
    site_config,
    airfield,
    instructor,
    student,
    monkeypatch,
    zone_and_instant,
    flight_date,
    overdue,
):
    """The display agrees with the command about which day it is."""
    zone, instant = zone_and_instant
    at_club_instant(monkeypatch, site_config, zone_and_instant)
    fly(airfield, instructor, student, days_ago=0, today=flight_date)
    reminder = Notification.objects.create(
        user=instructor,
        message=f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)",
        url="/instructors/",
        created_at=instant,
    )

    assert (reminder in get_display_notifications(instructor)) is overdue


@pytest.mark.django_db
def test_report_for_a_flight_seven_club_days_old_dismisses_the_reminder(
    site_config, airfield, instructor, student, monkeypatch
):
    """Seven days old by the club's date, six by the server's."""
    club_date = at_club_instant(monkeypatch, site_config, CLUB_AHEAD)
    log_date = fly(airfield, instructor, student, days_ago=7, today=club_date)
    call_command("notify_late_sprs")
    assert notices(instructor).filter(dismissed=False).count() == 1

    InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=log_date, report_text="x"
    )

    assert notices(instructor).filter(dismissed=False).count() == 0


@pytest.mark.django_db
def test_report_for_a_flight_six_club_days_old_dismisses_nothing(
    site_config, airfield, instructor, student, monkeypatch
):
    """Six days old by the club's date, seven by the server's.

    Such a report is not an overdue one, so the receiver does not look at
    the instructor's reminders: one left over with nothing overdue any more,
    which a report seven days old would dismiss, stays undismissed.
    """
    instant = CLUB_BEHIND[1]
    club_date = at_club_instant(monkeypatch, site_config, CLUB_BEHIND)
    recent = fly(airfield, instructor, student, days_ago=6, today=club_date)
    assert (timezone.localdate() - recent).days == 7
    stale = Notification.objects.create(
        user=instructor,
        message=EARLIER_OVERDUE_REMINDER,
        url="/instructors/",
        created_at=instant,
    )
    assert get_instructor_has_overdue_sprs(instructor) is False

    InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=recent, report_text="x"
    )

    stale.refresh_from_db()
    assert stale.dismissed is False


@pytest.mark.django_db
def test_overdue_path_counts_in_utc_without_a_site_configuration(
    airfield, instructor, student, monkeypatch
):
    """With no configuration row the club's date is the UTC date.

    At the instant used the UTC date is 15 June and the server's 14 June, so
    the flight is seven days old in UTC only.
    """
    assert not SiteConfiguration.objects.exists()
    instant = datetime(2026, 6, 15, 2, 0, tzinfo=dt_timezone.utc)
    monkeypatch.setattr(timezone, "now", lambda: instant)
    assert timezone.localdate() == date(2026, 6, 14)
    fly(airfield, instructor, student, days_ago=0, today=date(2026, 6, 8))

    (entry,) = get_overdue_sprs()[instructor]
    assert entry["days_outstanding"] == 7
    assert get_instructor_has_overdue_sprs(instructor) is True

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert "(7 days ago)" in mail.outbox[0].body


# --------------------------------------------------------------------------
# A failing date lookup: the page still renders and the report is still saved
# --------------------------------------------------------------------------


def store_invalid_club_timezone(site_config):
    """Store a ``club_timezone`` that is not a time zone, past validation."""
    SiteConfiguration.objects.filter(pk=site_config.pk).update(
        club_timezone="Not/A_Zone"
    )
    with pytest.raises(ZoneInfoNotFoundError):
        get_club_today()


@pytest.mark.django_db
def test_display_shows_notifications_unfiltered_when_the_overdue_check_fails(
    site_config, instructor, caplog
):
    reminder = Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )
    other = Notification.objects.create(user=instructor, message="Something else")
    store_invalid_club_timezone(site_config)

    with caplog.at_level("ERROR", logger="notifications.services"):
        shown = get_display_notifications(instructor)

    # Nothing is overdue, so the reminder would be left out had the check
    # succeeded.
    assert set(shown) == {reminder, other}
    (record,) = [r for r in caplog.records if r.name == "notifications.services"]
    assert f"user {instructor.pk}" in record.getMessage()
    assert record.exc_info[0] is ZoneInfoNotFoundError


@pytest.mark.django_db
def test_display_does_not_run_the_overdue_check_without_a_reminder(
    site_config, instructor
):
    """Only a reminder calls for a check, and only the checks read the date."""
    other = Notification.objects.create(user=instructor, message="Something else")

    with (
        patch("instructors.utils.get_instructor_has_outstanding_sprs") as outstanding,
        patch("instructors.utils.get_instructor_has_overdue_sprs") as overdue,
    ):
        assert get_display_notifications(instructor) == [other]

    outstanding.assert_not_called()
    overdue.assert_not_called()


@pytest.mark.django_db
def test_display_shows_the_notice_when_the_outstanding_check_fails(
    site_config, airfield, instructor, student, caplog
):
    """The consolidated notice, recognised through the state row."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notice = active_notice(instructor)
    other = Notification.objects.create(user=instructor, message="Something else")
    # Nothing is outstanding, so the notice would be left out had the check
    # succeeded.
    Flight.objects.all().delete()
    assert notice not in get_display_notifications(instructor)
    store_invalid_club_timezone(site_config)

    with caplog.at_level("ERROR", logger="notifications.services"):
        shown = get_display_notifications(instructor)

    # Everything in the display window, the notice included.
    assert {notice, other} <= set(shown)
    assert shown == list(Notification.objects.for_display(instructor))
    (record,) = [r for r in caplog.records if r.name == "notifications.services"]
    assert f"user {instructor.pk}" in record.getMessage()
    assert record.exc_info[0] is ZoneInfoNotFoundError


@pytest.mark.django_db
def test_display_error_outside_the_overdue_check_is_not_swallowed(
    site_config, instructor
):
    Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )

    with patch(
        "instructors.utils.is_overdue_spr_notification_message",
        side_effect=RuntimeError("not the overdue check"),
    ):
        with pytest.raises(RuntimeError, match="not the overdue check"):
            get_display_notifications(instructor)


def failing_query():
    """Stand in for the date lookup with a query the database rejects."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM spr_table_that_does_not_exist")


@pytest.mark.django_db
def test_database_error_in_the_date_lookup_leaves_the_callers_transaction_usable(
    site_config, airfield, instructor, student, caplog
):
    log_date = fly(airfield, instructor, student, days_ago=8)

    with caplog.at_level("ERROR", logger="instructors.signals"):
        with transaction.atomic():
            with patch("instructors.signals.get_club_today", failing_query):
                report = InstructionReport.objects.create(
                    student=student,
                    instructor=instructor,
                    report_date=log_date,
                    report_text="x",
                )
            # The caller's next query: it raises if the receiver's error
            # reached the caller's transaction.
            assert Member.objects.filter(pk=instructor.pk).exists()

    assert InstructionReport.objects.filter(pk=report.pk).exists()
    (record,) = [
        r
        for r in caplog.records
        if "refresh_spr_notice_on_report failed" in r.getMessage()
    ]
    assert f"instructor {instructor.pk}" in record.getMessage()
    assert f"report {report.pk}" in record.getMessage()


@pytest.mark.django_db
def test_database_error_in_the_overdue_check_leaves_the_callers_transaction_usable(
    site_config, instructor, caplog
):
    reminder = Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )

    with caplog.at_level("ERROR", logger="notifications.services"):
        with transaction.atomic():
            written = Notification.objects.create(
                user=instructor, message="Written before the display"
            )
            with patch(
                "instructors.utils.get_instructor_has_overdue_sprs",
                lambda user: failing_query(),
            ):
                shown = get_display_notifications(instructor)
            # The caller's next query: it raises if the check's error reached
            # the caller's transaction.
            assert Member.objects.filter(pk=instructor.pk).exists()

    assert set(shown) == {reminder, written}
    assert Notification.objects.filter(pk=written.pk).exists()
    (record,) = [r for r in caplog.records if r.name == "notifications.services"]
    assert f"user {instructor.pk}" in record.getMessage()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "failing",
    [
        "instructors.models.SPRReminderState.objects.filter",
        "instructors.utils.get_instructor_has_outstanding_sprs",
    ],
)
def test_database_error_in_the_notice_check_leaves_the_callers_transaction_usable(
    site_config, airfield, instructor, student, caplog, failing
):
    """The lookup of the notice through the state row, and its check."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notice = active_notice(instructor)
    Flight.objects.all().delete()

    def fail(*args, **kwargs):
        failing_query()

    with caplog.at_level("ERROR", logger="notifications.services"):
        with transaction.atomic():
            written = Notification.objects.create(
                user=instructor, message="Written before the display"
            )
            with patch(failing, fail):
                shown = get_display_notifications(instructor)
            # The caller's next query: it raises if the error reached the
            # caller's transaction.
            assert Member.objects.filter(pk=instructor.pk).exists()

    # Everything in the display window, the notice included.
    assert {notice, written} <= set(shown)
    assert shown == list(Notification.objects.for_display(instructor))
    assert Notification.objects.filter(pk=written.pk).exists()
    (record,) = [r for r in caplog.records if r.name == "notifications.services"]
    assert f"user {instructor.pk}" in record.getMessage()


@pytest.mark.django_db
def test_report_filed_with_an_invalid_club_timezone_is_saved_and_the_failure_named(
    site_config, airfield, instructor, student, caplog
):
    log_date = fly(airfield, instructor, student, days_ago=8)
    reminder = Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )
    store_invalid_club_timezone(site_config)

    with caplog.at_level("ERROR", logger="instructors.signals"):
        report = InstructionReport.objects.create(
            student=student,
            instructor=instructor,
            report_date=log_date,
            report_text="x",
        )

    assert InstructionReport.objects.filter(pk=report.pk).exists()
    reminder.refresh_from_db()
    assert reminder.dismissed is False
    (record,) = [
        r
        for r in caplog.records
        if "refresh_spr_notice_on_report failed" in r.getMessage()
    ]
    assert f"instructor {instructor.pk}, report {report.pk}" in record.getMessage()
    assert record.exc_info[0] is ZoneInfoNotFoundError


@pytest.mark.django_db
def test_database_error_in_the_notice_refresh_leaves_the_callers_transaction_usable(
    site_config, airfield, instructor, student, caplog
):
    log_date = fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notice = active_notice(instructor)

    with caplog.at_level("ERROR", logger="instructors.signals"):
        with transaction.atomic():
            with patch(
                "instructors.signals.refresh_spr_notice",
                lambda instructor: failing_query(),
            ):
                report = file_report(instructor, student, log_date)
            # The caller's next query: it raises if the receiver's error
            # reached the caller's transaction.
            assert Member.objects.filter(pk=instructor.pk).exists()

    assert InstructionReport.objects.filter(pk=report.pk).exists()
    notice.refresh_from_db()
    assert notice.dismissed is False
    (record,) = [
        r
        for r in caplog.records
        if "refresh_spr_notice_on_report failed" in r.getMessage()
    ]
    assert f"instructor {instructor.pk}, report {report.pk}" in record.getMessage()


@pytest.mark.django_db
def test_report_filed_with_an_invalid_club_timezone_leaves_the_notice_as_it_was(
    site_config, airfield, instructor, student, caplog
):
    """The refresh of the consolidated notice reads the club's date too."""
    log_date = fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notice = active_notice(instructor)
    store_invalid_club_timezone(site_config)

    with caplog.at_level("ERROR", logger="instructors.signals"):
        report = file_report(instructor, student, log_date)

    assert InstructionReport.objects.filter(pk=report.pk).exists()
    notice.refresh_from_db()
    assert notice.dismissed is False
    # Both steps read the club's date, so each fails and is logged.
    records = [
        r
        for r in caplog.records
        if "refresh_spr_notice_on_report failed" in r.getMessage()
    ]
    assert len(records) == 2
    assert "update the notice" in records[0].getMessage()
    assert "retire text-based reminders" in records[1].getMessage()
    for record in records:
        assert f"instructor {instructor.pk}, report {report.pk}" in record.getMessage()
        assert record.exc_info[0] is ZoneInfoNotFoundError


# --------------------------------------------------------------------------
# Wording: the e-mail says how long a report has been outstanding
# --------------------------------------------------------------------------

DURATION_AS_OVERDUE = re.compile(r"\d+\+?\s+(or more\s+)?days?\s+overdue", re.I)


def late_email_bodies(message):
    """Return the plain-text and the HTML body of a reminder e-mail."""
    return [message.body, message.alternatives[0][0]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "days_ago, options, heading",
    [
        (8, [], "NOTICE (outstanding for 7 or more days)"),
        (15, [], "REMINDER (outstanding for 14 or more days)"),
        (22, [], "WARNING (outstanding for 21 or more days)"),
        (26, ["--max-days=45"], "URGENT (outstanding for 25 or more days)"),
    ],
)
def test_late_email_states_how_long_reports_have_been_outstanding(
    site_config, airfield, instructor, student, days_ago, options, heading
):
    fly(airfield, instructor, student, days_ago=days_ago)

    call_command("notify_late_sprs", *options)

    message = mail.outbox[0]
    assert not DURATION_AS_OVERDUE.search(str(message.subject))
    for body in late_email_bodies(message):
        assert heading in body
        assert f"({days_ago} days ago)" in body
        assert not DURATION_AS_OVERDUE.search(body)


@pytest.mark.django_db
def test_overdue_entries_carry_days_outstanding(airfield, instructor, student):
    fly(airfield, instructor, student, days_ago=9)

    (entry,) = get_overdue_sprs()[instructor]

    assert entry["days_outstanding"] == 9
    assert "days_overdue" not in entry


def test_text_of_reminders_already_stored_is_still_recognised():
    """Text-based reminders carry exactly these words."""
    assert OVERDUE_SPR_NOTIFICATION_FRAGMENT == "overdue Student Progress Report"
    assert PENDING_SPR_NOTIFICATION_FRAGMENT == "pending Student Progress Report"
    assert is_overdue_spr_notification_message(
        "📌 You have 1 overdue Student Progress Report(s)"
    )


@pytest.mark.django_db
def test_reminder_stored_with_the_earlier_text_is_dismissed_and_hidden(
    site_config, airfield, instructor, student
):
    """A row as an earlier version wrote it: literal text, plain link."""
    log_date = fly(airfield, instructor, student, days_ago=8)
    stored = Notification.objects.create(
        user=instructor,
        message="📝 You have 1 overdue Student Progress Report(s)",
        url="/instructors/",
    )
    assert stored in get_display_notifications(instructor)

    # Hidden once nothing is overdue, even if it was not dismissed.
    Flight.objects.all().delete()
    assert stored not in get_display_notifications(instructor)

    # Dismissed when the last overdue report is filed.
    fly(airfield, instructor, student, days_ago=8)
    InstructionReport.objects.create(
        student=student, instructor=instructor, report_date=log_date, report_text="x"
    )
    stored.refresh_from_db()
    assert stored.dismissed is True


# --------------------------------------------------------------------------
# FINAL: the last weekly run that still finds the report
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "max_days, levels_by_age",
    [
        (
            30,
            {
                7: "NOTICE",
                13: "NOTICE",
                14: "REMINDER",
                20: "REMINDER",
                21: "WARNING",
                23: "WARNING",
                24: "FINAL",
                25: "FINAL",
                29: "FINAL",
                30: "FINAL",
            },
        ),
        # A longer look-back leaves room for URGENT below FINAL.
        (45, {24: "WARNING", 25: "URGENT", 38: "URGENT", 39: "FINAL", 45: "FINAL"}),
        (32, {24: "WARNING", 25: "URGENT", 26: "FINAL"}),
        (31, {24: "WARNING", 25: "FINAL"}),
        # The narrowest look-back in which a flight can still get a NOTICE
        # before its FINAL.
        (14, {7: "NOTICE", 8: "FINAL", 14: "FINAL"}),
        # A look-back with room for one weekly run only: the first reminder
        # is also the last.
        (13, {7: "FINAL", 13: "FINAL"}),
        (7, {7: "FINAL"}),
    ],
)
def test_escalation_level_depends_on_the_look_back(max_days, levels_by_age):
    seen = {age: get_spr_escalation_level(age, max_days) for age in levels_by_age}
    assert seen == levels_by_age


REPO_ROOT = Path(__file__).resolve().parents[2]
WEEKDAY = r"(?:[0-7]|mon|tue|wed|thu|fri|sat|sun)"
# Five cron fields: one minute, one hour, any day of the month, any month
# and a single day of the week.
WEEKLY_CRON = re.compile(rf"\d{{1,2}} \d{{1,2}} \* \* {WEEKDAY}", re.I)
# A systemd calendar: a single weekday, any date and one time of day.
WEEKLY_CALENDAR = re.compile(
    r"(?:mon|tue|wed|thu|fri|sat|sun)[a-z]* \*-\*-\* \d{1,2}:\d{2}(?::\d{2})?(?: UTC)?",
    re.I,
)


def late_spr_cron_schedule(relative_path):
    """Return the schedule from the generated standalone CronJob manifest."""
    documents = re.split(r"(?m)^---\s*$", (REPO_ROOT / relative_path).read_text())
    (document,) = [d for d in documents if re.search(r"(?m)^\s*- notify_late_sprs$", d)]
    (schedule,) = re.findall(r'(?m)^  schedule: "([^"]*)"', document)
    return schedule


def late_spr_catalog_value(field):
    """Return a schedule field from the catalog used by both Ansible roles."""
    catalog = REPO_ROOT / "infrastructure/ansible/scheduled-jobs.yml"
    (job,) = [
        job
        for job in yaml.safe_load(catalog.read_text())
        if job["command"] == "notify_late_sprs"
    ]
    return job[field]


@pytest.mark.parametrize(
    "pattern, weekly, not_weekly",
    [
        (
            WEEKLY_CRON,
            ["0 10 * * 1", "30 6 * * sun"],
            ["0 10 * * *", "0 10 * * 1,4", "0 10 */3 * *", "0 10 1 * *", "0 * * * 1"],
        ),
        (
            WEEKLY_CALENDAR,
            ["Mon *-*-* 10:00:00 UTC", "Sunday *-*-* 06:30"],
            ["*-*-* 10:00:00 UTC", "Mon,Thu *-*-* 10:00:00 UTC", "*-*-01 07:00:00 UTC"],
        ),
    ],
)
def test_weekly_schedule_patterns_tell_weekly_from_other_schedules(
    pattern, weekly, not_weekly
):
    assert all(pattern.fullmatch(schedule) for schedule in weekly)
    assert not any(pattern.fullmatch(schedule) for schedule in not_weekly)


@pytest.mark.parametrize(
    "read, source, pattern",
    [
        (late_spr_cron_schedule, "k8s-cronjobs.yaml", WEEKLY_CRON),
        (late_spr_catalog_value, "schedule", WEEKLY_CRON),
        (late_spr_catalog_value, "calendar", WEEKLY_CALENDAR),
    ],
)
def test_reminder_interval_matches_the_schedule_of_every_deployment(
    read, source, pattern
):
    """FINAL lands on the last run only while the job runs once a week."""
    schedule = read(source)

    assert pattern.fullmatch(schedule), (source, schedule)
    assert SPR_REMINDER_INTERVAL_DAYS == 7


@pytest.mark.django_db
@pytest.mark.parametrize(
    "first_age, expected_levels",
    [
        # first_age is the flight's age on the first weekly run after it; for
        # the Monday schedule 1 is a Sunday flight, 2 a Saturday flight and
        # so on to 7 for a flight on the previous Monday.
        (1, [None, "NOTICE", "REMINDER", "WARNING", "FINAL", None]),
        (2, [None, "NOTICE", "REMINDER", "WARNING", "FINAL", None]),
        (3, [None, "NOTICE", "REMINDER", "FINAL", None, None]),
        (4, [None, "NOTICE", "REMINDER", "FINAL", None, None]),
        (5, [None, "NOTICE", "REMINDER", "FINAL", None, None]),
        (6, [None, "NOTICE", "REMINDER", "FINAL", None, None]),
        (7, ["NOTICE", "REMINDER", "WARNING", "FINAL", None, None]),
    ],
)
def test_late_levels_seen_by_a_weekly_schedule(
    airfield, instructor, student, first_age, expected_levels
):
    today = get_club_today()
    fly(airfield, instructor, student, days_ago=first_age, today=today)

    seen = []
    for week in range(len(expected_levels)):
        overdue = get_overdue_sprs(as_of_date=today + timedelta(weeks=week))
        entries = overdue.get(instructor, [])
        seen.append(entries[0]["escalation_level"] if entries else None)

    assert seen == expected_levels


@pytest.mark.django_db
@pytest.mark.parametrize("max_days", [10, 13, 14, 20, 30, 31, 32, 45, 60])
def test_weekly_runs_end_every_report_on_final(airfield, instructor, student, max_days):
    """Whatever the weekday and the look-back, the last weekly reminder is FINAL.

    A look-back below 13 days is narrower than a week, so some weekdays'
    flights are never 7 to ``max_days`` days old on a run day and get no
    reminder at all.
    """
    today = get_club_today()
    weekdays_reminded = 0
    for first_age in range(1, 8):
        Flight.objects.all().delete()
        Logsheet.objects.all().delete()
        fly(airfield, instructor, student, days_ago=first_age, today=today)
        seen = []
        for week in range(max_days // 7 + 2):
            overdue = get_overdue_sprs(
                max_days=max_days, as_of_date=today + timedelta(weeks=week)
            )
            seen.extend(e["escalation_level"] for e in overdue.get(instructor, []))
        if not seen:
            continue
        weekdays_reminded += 1
        assert seen[-1] == "FINAL", (max_days, first_age, seen)
        assert seen.count("FINAL") == 1, (max_days, first_age, seen)

    # The look-back holds the ages 7 to max_days, and a weekly run sees one
    # age per weekday of flight: all seven from a look-back of 13.
    assert weekdays_reminded == min(7, max_days - 6)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "days_ago, options, final_from",
    [
        (24, [], 24),
        (30, [], 24),
        (39, ["--max-days=45"], 39),
        (8, ["--max-days=10"], 7),
    ],
)
def test_late_final_email_says_what_final_means(
    site_config, airfield, instructor, student, days_ago, options, final_from
):
    fly(airfield, instructor, student, days_ago=days_ago)

    call_command("notify_late_sprs", *options)

    message = mail.outbox[0]
    assert message.subject.startswith("FINAL NOTICE: ")
    max_days = options[0].split("=")[1] if options else "30"
    for body in late_email_bodies(message):
        assert f"FINAL NOTICE (outstanding for {final_from} or more days)" in body
        assert (
            "These reports are in their last week of reminders; none is sent "
            f"once a report is more than {max_days} days old."
        ) in body
        assert f"({days_ago} days ago)" in body
        assert not DURATION_AS_OVERDUE.search(body)
        assert "after deadline" not in body
    assert notices(instructor).get().message.startswith("🚨")


@pytest.mark.django_db
def test_late_report_reaching_final_is_a_new_reminder(
    site_config, airfield, instructor, student, monkeypatch
):
    """The hold compares levels under the same rule as the e-mail."""
    log_date = fly(airfield, instructor, student, days_ago=23)
    call_command("notify_late_sprs")
    assert not mail.outbox[0].subject.startswith("FINAL NOTICE: ")

    shift_today(monkeypatch, 1)
    assert (get_club_today() - log_date).days == 24
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert mail.outbox[1].subject.startswith("FINAL NOTICE: ")

    # 25 days old the day after: FINAL still, so the hold applies.
    shift_today(monkeypatch, 2)
    assert (get_club_today() - log_date).days == 25
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 2


@pytest.mark.django_db
def test_late_dry_run_reports_levels_for_its_look_back(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=28)

    assert "(1 FINAL)" in output_of("notify_late_sprs", "--dry-run")
    assert "(1 URGENT)" in output_of("notify_late_sprs", "--dry-run", "--max-days=45")


# --------------------------------------------------------------------------
# Structured reminder state: one notice, recorded e-mails, recorded failures
# --------------------------------------------------------------------------

NOTICE_FRAGMENT = "outstanding Student Progress Report"
# A pending run aimed here has nobody to remind, so all it does is bring the
# current notices up to date.
NO_FLIGHTS_DATE = "2000-01-01"


def spr_state(member):
    from instructors.models import SPRReminderState

    return SPRReminderState.objects.get(instructor=member)


def obligations(member):
    from instructors.models import SPRReminderObligation

    return SPRReminderObligation.objects.filter(instructor=member)


def age_reminder_records(member, age):
    """Make every time recorded about ``member``'s reminders ``age`` older.

    Stands for that much time passing between two runs.
    """
    from django.db.models import F

    from instructors.models import SPRReminderObligation, SPRReminderState

    stamps = {
        SPRReminderObligation: (
            "first_noticed_at",
            "raised_at",
            "pending_emailed_at",
            "overdue_emailed_at",
        ),
        SPRReminderState: ("last_emailed_at", "last_failure_at", "first_refused_at"),
    }
    for model, fields in stamps.items():
        for field in fields:
            model.objects.filter(
                instructor=member, **{f"{field}__isnull": False}
            ).update(**{field: F(field) - age})
    Notification.objects.filter(
        pk__in=SPRReminderState.objects.filter(instructor=member).values("notice_id")
    ).update(created_at=F("created_at") - age)


def file_report(instructor, student, report_date):
    return InstructionReport.objects.create(
        student=student,
        instructor=instructor,
        report_date=report_date,
        report_text="Done",
    )


def active_notice(member):
    """Return the member's current notice: the one their state row links."""
    return Notification.objects.get(pk=spr_state(member).notice_id, dismissed=False)


@pytest.mark.django_db
def test_weekly_runs_email_again_and_keep_one_notice(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    first = active_notice(instructor)
    assert spr_state(instructor).notice_id == first.pk

    for _ in range(3):
        age_reminder_records(instructor, timedelta(days=7))
        call_command("notify_late_sprs")

    assert len(mail.outbox) == 4
    assert notices(instructor).count() == 1
    assert active_notice(instructor).pk == first.pk


@pytest.mark.django_db
def test_notice_lists_the_outstanding_reports_and_the_highest_level(
    site_config, airfield, instructor, student, second_student
):
    old = fly(airfield, instructor, student, days_ago=15)
    recent = fly(airfield, instructor, second_student, days_ago=2)

    call_command("notify_late_sprs")

    message = active_notice(instructor).message
    assert message.startswith(OVERDUE_URGENCY_EMOJI["REMINDER"])
    assert f"2 {NOTICE_FRAGMENT}(s)" in message
    assert "1 of them outstanding for 7 or more days (REMINDER)" in message
    assert f"Alice Member ({notice_date(old)})" in message
    assert f"Bob Member ({notice_date(recent)})" in message
    # No ISO date: logsheet.signals takes one for its own notification.
    assert not re.search(r"\d{4}-\d{2}-\d{2}", message)
    assert not DURATION_AS_OVERDUE.search(message)
    # Not the wording by which text-based reminders are recognised.
    assert OVERDUE_SPR_NOTIFICATION_FRAGMENT not in message
    assert PENDING_SPR_NOTIFICATION_FRAGMENT not in message
    # The e-mail is about the overdue report only.
    assert "1 Overdue Report(s)" in mail.outbox[0].subject


@pytest.mark.django_db
def test_both_commands_share_the_one_notice(
    site_config, airfield, instructor, student, second_student
):
    fly(airfield, instructor, student, days_ago=8)
    recent = fly(airfield, instructor, second_student, days_ago=2)

    call_command("notify_late_sprs")
    call_command("notify_pending_sprs", f"--flight-date={recent.isoformat()}")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1
    assert obligations(instructor).count() == 2
    overdue = obligations(instructor).get(student=student)
    pending = obligations(instructor).get(student=second_student)
    assert overdue.overdue_level_emailed == "NOTICE"
    assert overdue.overdue_emailed_at is not None
    assert overdue.pending_emailed_at is None
    assert pending.pending_emailed_at is not None
    assert pending.overdue_level_emailed == ""
    assert spr_state(instructor).last_emailed_at is not None


@pytest.mark.django_db
def test_completing_one_of_several_reports_updates_the_notice_and_sends_nothing(
    site_config, airfield, instructor, student, second_student
):
    done = fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=9)
    call_command("notify_late_sprs")
    assert "Alice Member" in active_notice(instructor).message

    file_report(instructor, student, done)

    # Updated when the report is filed, before any run.
    message = active_notice(instructor).message
    assert "Alice Member" not in message
    assert "Bob Member" in message
    assert f"1 {NOTICE_FRAGMENT}(s)" in message

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_completing_the_last_report_retires_the_notice(
    site_config, airfield, instructor, student
):
    done = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    assert active_notice(instructor)

    file_report(instructor, student, done)

    assert notices(instructor).filter(dismissed=False).count() == 0
    assert spr_state(instructor).notice_id is None
    # What was communicated is kept.
    assert obligations(instructor).get().pending_emailed_at is not None


@pytest.mark.django_db
def test_report_added_to_a_reminded_day_joins_the_notice_without_an_email(
    site_config, airfield, instructor, student, second_student, monkeypatch
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]
    call_command(*args)
    assert "Bob Member" not in active_notice(instructor).message

    # The logsheet is corrected: one more instruction flight that day.
    fly(airfield, instructor, second_student, days_ago=2)
    call_command("notify_pending_sprs")
    call_command(*args)

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1
    assert "Bob Member" in active_notice(instructor).message
    added = obligations(instructor).get(student=second_student)
    assert added.first_noticed_at is not None
    assert added.pending_emailed_at is None

    # The next scheduled reminder that covers the day includes it.
    shift_today(monkeypatch, 5)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert "2 Overdue Report(s)" in mail.outbox[1].subject
    assert "Bob Member" in mail.outbox[1].body
    assert notices(instructor).count() == 1


def run_that_reminds_nobody(command):
    """Run ``command`` so that only its refresh at the start has an effect.

    The pending command is given a date without flights, and the overdue
    one is made to find no overdue report.
    """
    if command == "notify_pending_sprs":
        call_command(command, f"--flight-date={NO_FLIGHTS_DATE}")
        return
    with patch(
        "instructors.management.commands.notify_late_sprs.get_overdue_sprs",
        return_value={},
    ):
        call_command(command)


EITHER_COMMAND = pytest.mark.parametrize(
    "command", ["notify_late_sprs", "notify_pending_sprs"]
)


@pytest.mark.django_db
@EITHER_COMMAND
def test_report_added_while_the_notice_is_current_appears_at_the_next_run(
    site_config, airfield, instructor, student, second_student, command
):
    """Either command brings every current notice up to date."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    fly(airfield, instructor, second_student, days_ago=3)
    run_that_reminds_nobody(command)

    assert len(mail.outbox) == 1
    assert "Bob Member" in active_notice(instructor).message
    assert notices(instructor).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
@pytest.mark.parametrize("failure", ["raises", "sends nothing"])
def test_failed_send_leaves_the_notice_and_records_the_failure(
    site_config, airfield, instructor, student, command, days_ago, failure
):
    fly(airfield, instructor, student, days_ago=days_ago)
    send_path = LATE_SEND if command == "notify_late_sprs" else PENDING_SEND
    if failure == "raises":
        error = SMTPException("451 try again later <inst@example.com>")
        failing_send = patch(send_path, side_effect=error)
    else:
        failing_send = patch(send_path, return_value=0)

    with failing_send:
        with pytest.raises(CommandError):
            call_command(command)

    assert mail.outbox == []
    notice = active_notice(instructor)
    state = spr_state(instructor)
    assert state.notice_id == notice.pk
    assert state.last_emailed_at is None
    assert state.consecutive_failures == 1
    assert state.failed_address == "inst@example.com"
    assert state.failure_permanent is False
    assert state.last_failure_at is not None
    assert state.failure_error_class == (
        "SMTPException" if failure == "raises" else "NothingSent"
    )
    record = obligations(instructor).get()
    assert record.first_noticed_at is not None
    assert record.pending_emailed_at is None
    assert record.overdue_emailed_at is None
    assert record.overdue_level_emailed == ""

    # The retry delivers and does not add a second notice.
    call_command(command)

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1
    state = spr_state(instructor)
    assert state.notice_id == notice.pk
    assert state.last_emailed_at is not None
    assert state.consecutive_failures == 0
    assert state.failed_address == ""
    assert state.failure_error_class == ""


@pytest.mark.django_db
def test_three_temporary_failures_stop_the_pending_retries_until_the_address_changes(
    site_config, airfield, instructor, student, caplog
):
    """The temporary hold; ``notify_late_sprs`` has none."""
    command, send_path = "notify_pending_sprs", PENDING_SEND
    fly(airfield, instructor, student, days_ago=2)

    with patch(send_path, side_effect=SMTPException("server is down")) as send:
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command(command)
        assert send.call_count == 3
        assert spr_state(instructor).consecutive_failures == 3

        # The fourth run inside the window does not try, and does not fail.
        with caplog.at_level("WARNING", logger=REMINDER_LOGGER):
            printed = output_of(command)
        assert send.call_count == 3

    assert f"pk={instructor.pk}" in printed
    assert "inst@example.com" not in printed
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == REMINDER_LOGGER and r.levelname == "WARNING"
    ]
    assert len(warnings) == 1
    assert f"pk={instructor.pk}" in warnings[0]
    assert "inst@example.com" not in warnings[0]
    assert notices(instructor).count() == 1
    assert mail.outbox == []

    instructor.email = "new@example.com"
    instructor.save()
    call_command(command)

    assert [m.to for m in mail.outbox] == [["new@example.com"]]
    assert notices(instructor).count() == 1
    assert spr_state(instructor).consecutive_failures == 0


@pytest.mark.django_db
def test_late_failure_more_than_the_window_after_the_last_starts_a_fresh_count(
    site_config, airfield, instructor, student
):
    """``notify_late_sprs`` has no temporary hold; this is about the count."""
    fly(airfield, instructor, student, days_ago=8)
    with patch(LATE_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_late_sprs")
        age_reminder_records(instructor, timedelta(hours=13))

        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

        assert send.call_count == 4
    assert spr_state(instructor).consecutive_failures == 1


def refused_recipient(code=550):
    from smtplib import SMTPRecipientsRefused

    return SMTPRecipientsRefused({"inst@example.com": (code, b"5.1.1 user unknown")})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_repeated_refusal_is_recorded_as_permanent_and_not_retried(
    site_config, airfield, instructor, student, command, days_ago, caplog
):
    fly(airfield, instructor, student, days_ago=days_ago)
    send_path = LATE_SEND if command == "notify_late_sprs" else PENDING_SEND

    with patch(send_path, side_effect=refused_recipient()) as send:
        with caplog.at_level("WARNING", logger=REMINDER_LOGGER):
            out = StringIO()
            with pytest.raises(CommandError):
                call_command(command, stdout=out)
            age_reminder_records(instructor, timedelta(hours=13))
            # Refused again: reported, but the job does not fail for it.
            printed = out.getvalue() + output_of(command)
            age_reminder_records(instructor, timedelta(days=6))
            printed += output_of(command)
        assert send.call_count == 2
        assert "permanent hold" in printed

        state = spr_state(instructor)
        assert state.failure_permanent is True
        assert state.failure_error_class == "SMTPRecipientsRefused"
        assert state.last_emailed_at is None
        assert notices(instructor).count() == 1
        assert f"pk={instructor.pk}" in printed
        logged = " ".join(r.getMessage() for r in caplog.records)
        assert f"pk={instructor.pk}" in logged
        assert "was refused by the mail server" in logged
        for text in (printed, logged):
            assert "inst@example.com" not in text
            assert "user unknown" not in text

        # An operator can still ask for another attempt.
        output_of(command, "--resend")
        assert send.call_count == 3

    instructor.email = "new@example.com"
    instructor.save()
    age_reminder_records(instructor, timedelta(days=7))
    call_command(command)
    assert [m.to for m in mail.outbox] == [["new@example.com"]]


@pytest.mark.django_db
def test_recipient_refused_with_a_temporary_code_is_retried(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)

    with patch(LATE_SEND, side_effect=refused_recipient(451)):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    assert spr_state(instructor).failure_permanent is False
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_malformed_address_gets_the_notice_and_no_send_is_attempted(
    site_config, airfield, student, command, days_ago
):
    broken = make_member_with_stored_email("broken", "not an address")
    fly(airfield, broken, student, days_ago=days_ago)
    send_path = LATE_SEND if command == "notify_late_sprs" else PENDING_SEND

    with patch(send_path) as send:
        printed = output_of(command)
        printed += output_of(command)

    send.assert_not_called()
    assert notices(broken).count() == 1
    assert active_notice(broken)
    state = spr_state(broken)
    assert state.failure_permanent is True
    assert state.failed_address == "not an address"
    assert state.last_emailed_at is None
    assert "not an address" not in printed
    assert f"pk={broken.pk}" in printed


@pytest.mark.django_db
def test_member_dismissed_notice_stays_dismissed_until_a_reminder_is_due(
    site_config, airfield, instructor, student, second_student
):
    done = fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=9)
    call_command("notify_late_sprs")
    dismissed = active_notice(instructor)
    notices(instructor).update(dismissed=True)

    # Neither a filed report nor a run with nothing due brings it back.
    file_report(instructor, student, done)
    call_command("notify_late_sprs")
    call_command("notify_pending_sprs", f"--flight-date={NO_FLIGHTS_DATE}")

    assert notices(instructor).count() == 1
    assert notices(instructor).filter(dismissed=False).count() == 0
    assert not [
        n for n in get_display_notifications(instructor) if NOTICE_FRAGMENT in n.message
    ]

    # The next weekly reminder writes a fresh one.
    age_reminder_records(instructor, timedelta(days=7))
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2
    fresh = active_notice(instructor)
    assert fresh.pk != dismissed.pk
    assert spr_state(instructor).notice_id == fresh.pk
    assert "Bob Member" in fresh.message


@pytest.mark.django_db
def test_text_based_reminders_are_dismissed_when_the_notice_is_written(
    site_config, airfield, instructor, other_instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    old_overdue = Notification.objects.create(
        user=instructor,
        message=f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)",
        url="/instructors/#spr-overdue-0123456789abcdef",
        created_at=timezone.now() - timedelta(days=7),
    )
    old_pending = Notification.objects.create(
        user=instructor,
        message=f"You have 1 {PENDING_SPR_NOTIFICATION_FRAGMENT}(s) from 2026-01-01.",
        url="/instructors/",
    )
    someone_elses = Notification.objects.create(
        user=other_instructor,
        message=f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)",
        url="/instructors/",
    )

    call_command("notify_late_sprs")

    for row in (old_overdue, old_pending, someone_elses):
        row.refresh_from_db()
    assert old_overdue.dismissed is True
    assert old_pending.dismissed is True
    assert someone_elses.dismissed is False
    assert notices(instructor).filter(dismissed=False).count() == 1
    assert NOTICE_FRAGMENT in active_notice(instructor).message
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_notice_is_displayed_only_while_a_report_is_outstanding(
    site_config, airfield, instructor, student
):
    """Recognised through the state row: its text has neither old fragment."""
    fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    notice = active_notice(instructor)
    assert not is_overdue_spr_notification_message(notice.message)
    assert notice in get_display_notifications(instructor)

    # Nothing is outstanding any more, and no run or filed report has
    # retired the notice yet.
    Flight.objects.all().delete()

    assert notice not in get_display_notifications(instructor)
    notice.refresh_from_db()
    assert notice.dismissed is False


@pytest.mark.django_db
@EITHER_COMMAND
def test_run_retires_a_notice_whose_reports_have_left_the_look_back(
    site_config, airfield, instructor, student, monkeypatch, command
):
    fly(airfield, instructor, student, days_ago=30)
    call_command("notify_late_sprs")
    assert active_notice(instructor)

    shift_today(monkeypatch, 1)
    call_command(command)

    assert notices(instructor).filter(dismissed=False).count() == 0
    assert spr_state(instructor).notice_id is None
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@EITHER_COMMAND
def test_run_of_either_command_brings_the_severity_up_to_date(
    site_config, airfield, instructor, student, monkeypatch, command
):
    fly(airfield, instructor, student, days_ago=23)
    call_command("notify_late_sprs")
    assert active_notice(instructor).message.startswith(
        OVERDUE_URGENCY_EMOJI["WARNING"]
    )

    shift_today(monkeypatch, 1)
    run_that_reminds_nobody(command)

    message = active_notice(instructor).message
    assert message.startswith(OVERDUE_URGENCY_EMOJI["FINAL"])
    assert "(FINAL)" in message
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_dry_run_records_nothing(
    site_config, airfield, instructor, student, command, days_ago
):
    from instructors.models import SPRReminderObligation, SPRReminderState

    fly(airfield, instructor, student, days_ago=days_ago)

    call_command(command, "--dry-run")

    assert SPRReminderState.objects.count() == 0
    assert SPRReminderObligation.objects.count() == 0
    assert reminders().count() == 0


@pytest.mark.django_db
@EITHER_COMMAND
def test_deleted_notice_row_is_replaced_by_the_next_run_with_no_reminder_due(
    site_config, airfield, instructor, student, command
):
    """As after ``cleanup_old_notifications`` removed the row."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    call_command("notify_pending_sprs")
    emails = len(mail.outbox)
    notices(instructor).delete()
    assert spr_state(instructor).notice_id is None

    # Nothing is due for them in either command by now.
    call_command(command)
    assert len(mail.outbox) == emails
    assert notices(instructor).count() == 1
    assert active_notice(instructor)


@pytest.mark.django_db
def test_notice_of_an_instructor_without_email_follows_the_reports(
    site_config, airfield, student, second_student
):
    no_email = make_member("noemail", "")
    done = fly(airfield, no_email, student, days_ago=8)
    fly(airfield, no_email, second_student, days_ago=2)

    call_command("notify_late_sprs")
    call_command("notify_late_sprs")

    assert notices(no_email).count() == 1
    assert f"2 {NOTICE_FRAGMENT}(s)" in active_notice(no_email).message
    state = spr_state(no_email)
    assert state.last_emailed_at is None
    assert state.consecutive_failures == 0
    assert not obligations(no_email).exclude(overdue_emailed_at=None).exists()

    file_report(no_email, student, done)
    assert f"1 {NOTICE_FRAGMENT}(s)" in active_notice(no_email).message


@pytest.mark.django_db
def test_pending_date_outside_the_look_back_is_emailed_once_without_a_notice(
    site_config, airfield, instructor, student
):
    """The notice covers the look-back; an explicit older date is e-mail only."""
    flight_date = fly(airfield, instructor, student, days_ago=40)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]

    call_command(*args)
    call_command(*args)

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 0
    record = obligations(instructor).get()
    assert record.pending_emailed_at is not None
    assert record.first_noticed_at is None


# --------------------------------------------------------------------------
# The first runs after the upgrade, with only text-based reminders stored
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_first_overdue_run_after_upgrade_emails_once_more_inside_the_window(
    site_config, airfield, instructor, student
):
    """A text-based reminder, an hour old, does not hold the e-mail back."""
    fly(airfield, instructor, student, days_ago=8)
    earlier = Notification.objects.create(
        user=instructor,
        message=f"📌 You have 1 {OVERDUE_SPR_NOTIFICATION_FRAGMENT}(s)",
        url="/instructors/#spr-overdue-0123456789abcdef",
        created_at=timezone.now() - timedelta(hours=1),
    )

    call_command("notify_late_sprs")
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    earlier.refresh_from_db()
    assert earlier.dismissed is True
    assert notices(instructor).filter(dismissed=False).count() == 1


@pytest.mark.django_db
def test_first_pending_run_after_upgrade_does_not_repeat_an_earlier_reminder(
    site_config, airfield, instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    earlier = Notification.objects.create(
        user=instructor,
        message=(
            f"You have 1 {PENDING_SPR_NOTIFICATION_FRAGMENT}(s) "
            f"from {flight_date.isoformat()}."
        ),
        url="/instructors/",
        dismissed=True,
    )

    printed = output_of("notify_pending_sprs")
    call_command("notify_pending_sprs", f"--flight-date={flight_date.isoformat()}")

    assert "has an instructor still to remind" in printed
    assert mail.outbox == []
    # The explicit run reached the instructor, so the report is now in the
    # one notice; the earlier row still stands for the e-mail.
    assert notices(instructor).exclude(pk=earlier.pk).get().dismissed is False
    assert obligations(instructor).get().pending_emailed_at is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_retry_of_a_failed_email_does_not_bring_back_a_dismissed_notice(
    site_config, airfield, instructor, student, command, days_ago
):
    fly(airfield, instructor, student, days_ago=days_ago)
    send_path = LATE_SEND if command == "notify_late_sprs" else PENDING_SEND
    with patch(send_path, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command(command)
    notices(instructor).update(dismissed=True)

    call_command(command)

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 1
    assert notices(instructor).get().dismissed is True


@pytest.mark.django_db
def test_undeliverable_instructor_is_not_shown_a_dismissed_notice_again_daily(
    site_config, airfield, student
):
    broken = make_member_with_stored_email("broken", "not an address")
    fly(airfield, broken, student, days_ago=2)
    call_command("notify_pending_sprs")
    notices(broken).update(dismissed=True)

    call_command("notify_pending_sprs")
    call_command("notify_pending_sprs")

    assert notices(broken).count() == 1
    assert notices(broken).get().dismissed is True


# --------------------------------------------------------------------------
# A report that turns up when the instructor has no current notice
# --------------------------------------------------------------------------


@pytest.mark.django_db
@EITHER_COMMAND
def test_report_added_after_the_notice_was_retired_gets_a_notice_and_no_email(
    site_config, airfield, instructor, student, second_student, command
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    file_report(instructor, student, flight_date)
    assert spr_state(instructor).notice_id is None

    # The logsheet is corrected after the day's only report was filed.
    fly(airfield, instructor, second_student, days_ago=2)
    call_command(command)
    call_command(command)

    assert len(mail.outbox) == 1
    assert notices(instructor).filter(dismissed=False).count() == 1
    assert "Bob Member" in active_notice(instructor).message
    assert active_notice(instructor) in get_display_notifications(instructor)
    added = obligations(instructor).get(student=second_student)
    assert added.first_noticed_at is not None
    assert added.pending_emailed_at is None


@pytest.mark.django_db
@EITHER_COMMAND
def test_report_never_noticed_gets_a_fresh_notice_after_the_member_dismissed_theirs(
    site_config, airfield, instructor, student, second_student, command
):
    fly(airfield, instructor, student, days_ago=3)
    call_command("notify_pending_sprs")
    notices(instructor).update(dismissed=True)

    # Nothing new: the dismissed notice is not brought back.
    call_command(command)
    assert notices(instructor).filter(dismissed=False).count() == 0

    fly(airfield, instructor, second_student, days_ago=3)
    call_command(command)

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 2
    fresh = active_notice(instructor)
    assert "Bob Member" in fresh.message and "Alice Member" in fresh.message
    assert spr_state(instructor).notice_id == fresh.pk


# --------------------------------------------------------------------------
# The date of the notice
# --------------------------------------------------------------------------


def write_past_save(member, **fields):
    Member.objects.filter(pk=member.pk).update(**fields)
    member.refresh_from_db()


@pytest.mark.django_db
@pytest.mark.parametrize("address", ["inst@example.com", ""])
def test_new_pending_date_moves_the_date_of_a_current_notice(
    site_config, airfield, instructor, student, second_student, address
):
    write_past_save(instructor, email=address)
    fly(airfield, instructor, student, days_ago=3)
    call_command("notify_pending_sprs")
    age_reminder_records(instructor, timedelta(days=1))
    notice = active_notice(instructor)
    before = notice.created_at

    fly(airfield, instructor, second_student, days_ago=1)
    call_command("notify_pending_sprs")

    notice.refresh_from_db()
    assert notice.created_at > before
    assert timezone.now() - notice.created_at < timedelta(minutes=5)
    assert notices(instructor).count() == 1

    # A run with nothing new for them leaves the date alone.
    moved = notice.created_at
    call_command("notify_pending_sprs")
    notice.refresh_from_db()
    assert notice.created_at == moved


@pytest.mark.django_db
@pytest.mark.parametrize("address", ["inst@example.com", ""])
def test_weekly_overdue_run_moves_the_date_of_the_notice(
    site_config, airfield, instructor, student, address
):
    write_past_save(instructor, email=address)
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(instructor, timedelta(days=7))
    notice = active_notice(instructor)
    aged = notice.created_at

    call_command("notify_late_sprs")

    notice.refresh_from_db()
    assert notice.created_at > aged
    assert timezone.now() - notice.created_at < timedelta(minutes=5)

    # A rerun inside the window is held back and does not move it again.
    moved = notice.created_at
    call_command("notify_late_sprs")
    notice.refresh_from_db()
    assert notice.created_at == moved


@pytest.mark.django_db
def test_instructor_with_something_always_outstanding_always_sees_the_notice(
    site_config, airfield, instructor, student
):
    """Flying every Saturday, each report filed a week late and never overdue
    on a Monday: the notice is on display at every weekly run.
    """
    today = get_club_today()
    day = today - timedelta(days=56)
    day -= timedelta(days=(day.weekday() - 5) % 7)  # a Saturday
    previous_flight = None
    mondays_checked = 0

    while day <= today:
        now = datetime.combine(day, time(7, 0), tzinfo=dt_timezone.utc)
        with patch("django.utils.timezone.now", return_value=now):
            call_command("notify_pending_sprs")
            if day.weekday() == 0:
                call_command("notify_late_sprs")
                if previous_flight is not None:
                    notice = spr_state(instructor).notice
                    assert notice is not None, day
                    assert notice in get_display_notifications(instructor), (
                        day,
                        now - notice.created_at,
                    )
                    mondays_checked += 1
            if day.weekday() == 5:
                fly(airfield, instructor, student, days_ago=0, today=day)
                if previous_flight is not None:
                    file_report(instructor, student, previous_flight)
                previous_flight = day
        # A row that took its date from the column default has the real time.
        Notification.objects.filter(created_at__gt=now).update(created_at=now)
        day += timedelta(days=1)

    assert mondays_checked >= 7
    assert notices(instructor).filter(dismissed=False).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("address", ["inst@example.com", ""])
def test_notice_dismissed_shortly_before_the_weekly_run_is_written_afresh(
    site_config, airfield, instructor, student, second_student, address
):
    write_past_save(instructor, email=address)
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(instructor, timedelta(days=7))
    notices(instructor).update(dismissed=True)

    # The morning of the weekly run: the daily job reminds of a new flying
    # day, which writes a fresh notice, and the member dismisses that one
    # too before the weekly job runs.
    fly(airfield, instructor, second_student, days_ago=1)
    call_command("notify_pending_sprs")
    assert active_notice(instructor)
    notices(instructor).update(dismissed=True)
    mails = len(mail.outbox)

    call_command("notify_late_sprs")

    assert notices(instructor).filter(dismissed=False).count() == 1
    assert active_notice(instructor) in get_display_notifications(instructor)
    assert len(mail.outbox) == mails + (1 if address else 0)


# --------------------------------------------------------------------------
# Temporary failures
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_failed_pending_sends_do_not_hold_back_the_weekly_overdue_email(
    site_config, airfield, instructor, student, second_student
):
    fly(airfield, instructor, student, days_ago=1)
    fly(airfield, instructor, second_student, days_ago=24)

    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
    assert spr_state(instructor).consecutive_failures == 3

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 1
    assert mail.outbox[0].subject.startswith("FINAL NOTICE")


@pytest.mark.django_db
def test_late_command_attempts_however_many_temporary_failures_are_recorded(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)

    with patch(LATE_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(5):
            with pytest.raises(CommandError):
                call_command("notify_late_sprs")

    assert send.call_count == 5
    assert spr_state(instructor).consecutive_failures == 5


@pytest.mark.django_db
def test_pending_run_counts_one_failure_per_instructor_however_many_dates(
    site_config, airfield, instructor, student
):
    for days_ago in (1, 2, 3, 4):
        fly(airfield, instructor, student, days_ago=days_ago)

    with patch(PENDING_SEND, side_effect=SMTPException("server is down")) as send:
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")

        assert send.call_count == 1
        assert spr_state(instructor).consecutive_failures == 1

        # The scheduler's retry is another run and tries again.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert send.call_count == 2
        assert spr_state(instructor).consecutive_failures == 2


@pytest.mark.django_db
def test_pending_run_that_holds_somebody_back_completes_and_says_so(
    site_config, airfield, instructor, student
):
    from instructors.spr_reminders import MAX_TEMPORARY_FAILURES

    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(MAX_TEMPORARY_FAILURES):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")

        printed = output_of("notify_pending_sprs")

        assert send.call_count == MAX_TEMPORARY_FAILURES

    summary = [line for line in log_lines(printed) if "were not e-mailed" in line]
    assert len(summary) == 1, printed
    assert summary[0].startswith("⚠️")
    assert (
        "1 instructor(s) were not e-mailed: temporary hold: 3 attempts in a "
        "row failed, the last within 12 hours; they are tried again after "
        "that, or with --resend" in summary[0]
    )


# --------------------------------------------------------------------------
# Permanent failures
# --------------------------------------------------------------------------


def relay_denies(*args, **kwargs):
    from smtplib import SMTPRecipientsRefused

    address = kwargs["recipient_list"][0]
    raise SMTPRecipientsRefused({address: (550, b"5.7.1 Relaying denied")})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago, send_path",
    [("notify_late_sprs", 8, LATE_SEND), ("notify_pending_sprs", 2, PENDING_SEND)],
)
def test_every_recipient_refused_fails_the_run_and_holds_nobody(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=days_ago)

    with patch(send_path, side_effect=relay_denies):
        with pytest.raises(CommandError) as excinfo:
            call_command(command)

    assert (
        "2 recipient(s) were refused by the mail server and nothing was "
        "accepted in this run" in str(excinfo.value)
    )
    assert "mail relay" in str(excinfo.value)
    for who in (instructor, other_instructor):
        state = spr_state(who)
        assert state.failure_permanent is False
        assert state.consecutive_failures == 1
        assert notices(who).count() == 1

    # With the relay repaired the next run delivers.
    call_command(command)
    assert sorted(m.to[0] for m in mail.outbox) == [
        "inst@example.com",
        "other@example.com",
    ]


@pytest.mark.django_db
def test_one_refused_recipient_among_accepted_ones_is_permanent(
    site_config, airfield, instructor, other_instructor, student
):
    from smtplib import SMTPRecipientsRefused

    from utils.email import send_mail as real_send_mail

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=8)

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise SMTPRecipientsRefused({"inst@example.com": (550, b"unknown")})
        return real_send_mail(*args, **kwargs)

    with patch(LATE_SEND, side_effect=send):
        call_command("notify_late_sprs")

    assert spr_state(instructor).failure_permanent is True
    assert [m.to for m in mail.outbox] == [["other@example.com"]]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_permanent_hold_expires_and_a_new_refusal_renews_it(
    site_config, airfield, instructor, student, command, days_ago
):
    from instructors.spr_reminders import PERMANENT_HOLD

    assert PERMANENT_HOLD == timedelta(days=7)
    fly(airfield, instructor, student, days_ago=days_ago)
    send_path = LATE_SEND if command == "notify_late_sprs" else PENDING_SEND

    with patch(send_path, side_effect=refused_recipient()) as send:
        with pytest.raises(CommandError):
            call_command(command)
        age_reminder_records(instructor, timedelta(hours=13))
        call_command(command)
        assert send.call_count == 2
        assert spr_state(instructor).failure_permanent is True

        age_reminder_records(instructor, timedelta(days=6))
        printed = output_of(command)
        assert send.call_count == 2
        assert "permanent hold" in printed

        # Seven days after the refusal: one more attempt, refused again.
        age_reminder_records(instructor, timedelta(days=1))
        call_command(command)
        assert send.call_count == 3
        state = spr_state(instructor)
        assert state.failure_permanent is True
        assert state.last_failure_at is not None
        assert timezone.now() - state.last_failure_at < timedelta(minutes=5)

        call_command(command)
        assert send.call_count == 3


# --------------------------------------------------------------------------
# What counts as a mail failure
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago, send_path",
    [("notify_late_sprs", 8, LATE_SEND), ("notify_pending_sprs", 2, PENDING_SEND)],
)
def test_error_that_is_not_a_mail_failure_is_not_counted_against_the_address(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
    caplog,
):
    from utils.email import send_mail as real_send_mail

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=days_ago)

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise TypeError(f"send_mail() got {kwargs['recipient_list']} and choked")
        return real_send_mail(*args, **kwargs)

    out = StringIO()
    with patch(send_path, side_effect=send), caplog.at_level("DEBUG"):
        with pytest.raises(CommandError) as excinfo:
            call_command(command, stdout=out)

    # Not a failure of the address, and the others were still reminded.
    state = spr_state(instructor)
    assert state.consecutive_failures == 0
    assert state.failed_address == ""
    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert "1 instructor(s)" in str(excinfo.value)
    logged = [r for r in caplog.records if r.name == REMINDER_LOGGER]
    assert any(f"pk={instructor.pk}" in r.getMessage() for r in logged)
    for record in logged:
        assert record.exc_info is None
        assert "inst@example.com" not in record.getMessage()
    assert "inst@example.com" not in out.getvalue() + str(excinfo.value)
    assert "TypeError" in out.getvalue()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error, error_class",
    [
        (
            ConnectionRefusedError("no route to inst@example.com"),
            "ConnectionRefusedError",
        ),
        (TimeoutError("timed out"), "TimeoutError"),
    ],
)
def test_connection_errors_are_temporary_mail_failures(
    site_config, airfield, instructor, student, error, error_class
):
    fly(airfield, instructor, student, days_ago=8)

    with patch(LATE_SEND, side_effect=error):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    state = spr_state(instructor)
    assert state.consecutive_failures == 1
    assert state.failure_permanent is False
    assert state.failure_error_class == error_class


@pytest.mark.django_db
def test_failed_send_log_gives_the_smtp_code_and_never_the_text(
    site_config, airfield, instructor, student, caplog
):
    from smtplib import SMTPDataError

    fly(airfield, instructor, student, days_ago=8)
    error = SMTPDataError(451, b"try later <inst@example.com>")

    with patch(LATE_SEND, side_effect=error), caplog.at_level("ERROR"):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    logged = [r for r in caplog.records if r.name == REMINDER_LOGGER]
    assert len(logged) == 1
    assert logged[0].exc_info is None
    message = logged[0].getMessage()
    assert f"pk={instructor.pk}" in message
    assert "SMTPDataError" in message and "451" in message
    assert "inst@example.com" not in message and "try later" not in message


@pytest.mark.django_db
def test_error_while_recording_a_failed_send_does_not_carry_the_address(
    site_config, airfield, instructor, student
):
    import traceback

    from django.db import OperationalError

    from instructors import spr_reminders

    flight_date = fly(airfield, instructor, student, days_ago=8)
    refused = refused_recipient(450)

    def send(address):
        raise refused

    with patch.object(
        spr_reminders, "_record_failure", side_effect=OperationalError("boom")
    ):
        with pytest.raises(OperationalError) as excinfo:
            spr_reminders.deliver_spr_reminder(
                kind=spr_reminders.OVERDUE,
                instructor=instructor,
                reports={(student.pk, flight_date): "NOTICE"},
                send_email=send,
            )

    text = "".join(traceback.format_exception(excinfo.value))
    assert "inst@example.com" not in text


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago, send_path",
    [("notify_late_sprs", 8, LATE_SEND), ("notify_pending_sprs", 2, PENDING_SEND)],
)
def test_failures_of_one_class_are_reported_as_a_backend_problem(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=days_ago)

    with patch(send_path, side_effect=ConnectionRefusedError("down")):
        with pytest.raises(CommandError) as excinfo:
            call_command(command)

    assert (
        str(excinfo.value).count(
            "all 2 sends failed with ConnectionRefusedError: check the mail backend"
        )
        == 1
    )


# --------------------------------------------------------------------------
# One instructor's error does not stop the others
# --------------------------------------------------------------------------


@pytest.mark.django_db
@EITHER_COMMAND
def test_notice_refresh_failing_for_one_instructor_does_not_stop_the_run(
    site_config, airfield, instructor, other_instructor, student, command, caplog
):
    from instructors import spr_reminders

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=8)
    call_command("notify_late_sprs")
    mail.outbox.clear()

    real_refresh = spr_reminders.refresh_spr_notice
    calls = []

    def refresh_failing_on_first_call(member, **kwargs):
        calls.append(member.pk)
        if len(calls) == 1:
            raise KeyError("UNKNOWN_LEVEL")
        return real_refresh(member, **kwargs)

    with (
        patch.object(
            spr_reminders,
            "refresh_spr_notice",
            side_effect=refresh_failing_on_first_call,
        ),
        caplog.at_level("ERROR", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command(command, "--resend")

    assert "1 instructor(s)" in str(excinfo.value)
    # Both current notices were visited, then the run went on to remind.
    assert set(calls) >= {instructor.pk, other_instructor.pk}
    if command == "notify_late_sprs":
        assert len(mail.outbox) == 2
    failed = [r for r in caplog.records if f"pk={calls[0]}" in r.getMessage()]
    assert len(failed) == 1
    assert failed[0].exc_info is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago, send_path, render_path",
    [
        ("notify_late_sprs", 8, LATE_SEND, LATE_RENDER),
        ("notify_pending_sprs", 2, PENDING_SEND, PENDING_RENDER),
    ],
)
def test_error_for_one_instructor_does_not_stop_the_others(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
    render_path,
    caplog,
):
    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        fly(airfield, who, student, days_ago=days_ago)

    render = render_failing_for_second_instructor()
    out = StringIO()
    with (
        patch(render_path, side_effect=render),
        caplog.at_level("ERROR", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command(command, stdout=out)

    assert len(mail.outbox) == 2
    assert "1 instructor(s)" in str(excinfo.value)
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert render.failed_for and render.failed_for in report[0]
    assert "RuntimeError" in report[0]
    assert "their reminder may not have been sent or recorded" in report[0]
    logged = [
        r.getMessage() for r in caplog.records if "RuntimeError" in r.getMessage()
    ]
    assert len(logged) == 1
    assert "pk=" in logged[0]
    # Where it was raised; the record carries no exception of its own.
    assert "_send_notification" in logged[0]
    assert all(r.exc_info is None for r in caplog.records)


@pytest.mark.django_db
def test_accepted_email_that_cannot_be_recorded_is_logged_as_such(
    site_config, airfield, instructor, other_instructor, student, caplog
):
    from django.db import OperationalError

    from instructors import spr_reminders

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=8)

    real_record = spr_reminders._record_delivery
    calls = []

    def record_failing_on_first_call(kind, member, reports):
        calls.append(member.pk)
        if len(calls) == 1:
            raise OperationalError("boom")
        return real_record(kind, member, reports)

    with (
        patch.object(
            spr_reminders, "_record_delivery", side_effect=record_failing_on_first_call
        ),
        caplog.at_level("ERROR", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    logged = [r.getMessage() for r in caplog.records if r.name == REMINDER_LOGGER]
    assert (
        f"accepted for instructor pk={calls[0]} but not recorded; the next run "
        "will repeat it"
    ) in " ".join(logged)

    # As the line says.
    call_command("notify_late_sprs")
    assert len(mail.outbox) == 3


# --------------------------------------------------------------------------
# What the output says about the notice
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_failed_send_for_a_date_outside_the_look_back_claims_no_notice(
    site_config, airfield, instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=40)
    out = StringIO()

    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError) as excinfo:
            call_command(
                "notify_pending_sprs",
                f"--flight-date={flight_date.isoformat()}",
                stdout=out,
            )

    assert notices(instructor).count() == 0
    printed = out.getvalue() + str(excinfo.value)
    assert "no current in-app notice" in printed
    assert "in-app notice is up to date" not in printed
    assert "They have the in-app notice" not in printed


@pytest.mark.django_db
def test_no_address_and_a_date_outside_the_look_back_is_not_called_notified(
    site_config, airfield, student
):
    no_email = make_member("noemail", "")
    flight_date = fly(airfield, no_email, student, days_ago=40)

    printed = output_of(
        "notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"
    )

    assert notices(no_email).count() == 0
    assert "Notified Noemail Member" not in printed
    assert "Sent pending SPR reminders" not in printed
    assert "no in-app notice was written" in printed


# --------------------------------------------------------------------------
# The lock
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_lock_found_released_at_the_end_is_logged(
    site_config, airfield, instructor, student, caplog
):
    from utils.email import send_mail as real_send_mail

    fly(airfield, instructor, student, days_ago=8)

    def send_after_losing_the_lock(*args, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_unlock(hashtext(%s))",
                [f"spr-reminder:{instructor.pk}"],
            )
        return real_send_mail(*args, **kwargs)

    with (
        patch(LATE_SEND, side_effect=send_after_losing_the_lock),
        caplog.at_level("WARNING", logger=REMINDER_LOGGER),
    ):
        call_command("notify_late_sprs")

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert f"pk={instructor.pk}" in warnings[0]
    assert "was not held" in warnings[0]
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_delivery_inside_a_transaction_is_refused(
    site_config, airfield, instructor, student
):
    from instructors import spr_reminders

    flight_date = fly(airfield, instructor, student, days_ago=8)
    sent = []

    with transaction.atomic():
        with pytest.raises(RuntimeError, match="inside a transaction"):
            spr_reminders.deliver_spr_reminder(
                kind=spr_reminders.OVERDUE,
                instructor=instructor,
                reports={(student.pk, flight_date): "NOTICE"},
                send_email=sent.append,
            )

    assert sent == []
    assert notices(instructor).count() == 0


# --------------------------------------------------------------------------
# The receiver on InstructionReport
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_report_filed_with_a_failing_notice_refresh_still_retires_earlier_reminders(
    site_config, airfield, instructor, student, caplog
):
    flight_date = fly(airfield, instructor, student, days_ago=8)
    earlier = Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )

    with (
        patch("instructors.signals.refresh_spr_notice", side_effect=KeyError("x")),
        caplog.at_level("ERROR", logger="instructors.signals"),
    ):
        report = file_report(instructor, student, flight_date)

    earlier.refresh_from_db()
    assert earlier.dismissed is True
    logged = [r.getMessage() for r in caplog.records if r.name == "instructors.signals"]
    assert len(logged) == 1
    assert f"instructor {instructor.pk}" in logged[0]
    assert f"report {report.pk}" in logged[0]


@pytest.mark.django_db
def test_report_filed_with_a_failing_earlier_reminder_check_still_updates_the_notice(
    site_config, airfield, instructor, student, caplog
):
    flight_date = fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    assert active_notice(instructor)
    Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )

    with (
        patch(
            "instructors.signals.get_instructor_has_overdue_sprs",
            side_effect=KeyError("x"),
        ),
        caplog.at_level("ERROR", logger="instructors.signals"),
    ):
        report = file_report(instructor, student, flight_date)

    assert spr_state(instructor).notice_id is None
    assert (
        not notices(instructor)
        .filter(dismissed=False, message__contains=NOTICE_FRAGMENT)
        .exists()
    )
    logged = [r.getMessage() for r in caplog.records if r.name == "instructors.signals"]
    assert len(logged) == 1
    assert f"instructor {instructor.pk}" in logged[0]
    assert f"report {report.pk}" in logged[0]


@pytest.mark.django_db
def test_filing_a_report_writes_no_notice_for_an_instructor_without_one(
    site_config, airfield, instructor, student, second_student
):
    from instructors.models import SPRReminderState

    flight_date = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, instructor, second_student, days_ago=2)

    file_report(instructor, student, flight_date)

    assert notices(instructor).count() == 0
    assert not SPRReminderState.objects.filter(instructor=instructor).exists()


# --------------------------------------------------------------------------
# The records
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_overdue_level_and_its_time_are_recorded_together(instructor, student):
    from django.db import IntegrityError

    from instructors.models import SPRReminderObligation

    for fields in (
        {"overdue_level_emailed": "NOTICE"},
        {"overdue_emailed_at": timezone.now()},
        {"overdue_level_emailed": "SOON", "overdue_emailed_at": timezone.now()},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            SPRReminderObligation.objects.create(
                instructor=instructor,
                student=student,
                flight_date=date(2026, 1, 1),
                **fields,
            )
    SPRReminderObligation.objects.create(
        instructor=instructor,
        student=student,
        flight_date=date(2026, 1, 1),
        overdue_level_emailed="FINAL",
        overdue_emailed_at=timezone.now(),
    )


@pytest.mark.django_db
def test_failure_fields_are_recorded_together(instructor, other_instructor):
    from django.db import IntegrityError

    from instructors.models import SPRReminderState

    for fields in (
        {"failed_address": "a@example.com"},
        {"consecutive_failures": 1},
        {"consecutive_failures": 1, "failed_address": "a@example.com"},
        {"failure_permanent": True},
        {"failure_error_class": "SMTPException"},
        {"last_failure_at": timezone.now()},
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            SPRReminderState.objects.create(instructor=instructor, **fields)
    SPRReminderState.objects.create(instructor=instructor)
    SPRReminderState.objects.create(
        instructor=other_instructor,
        consecutive_failures=1,
        failed_address="a@example.com",
        last_failure_at=timezone.now(),
    )


@pytest.mark.django_db
def test_a_notice_belongs_to_one_instructor(instructor, other_instructor):
    from django.db import IntegrityError

    from instructors.models import SPRReminderState

    notice = Notification.objects.create(user=instructor, message="x")
    SPRReminderState.objects.create(instructor=instructor, notice=notice)
    with pytest.raises(IntegrityError), transaction.atomic():
        SPRReminderState.objects.create(instructor=other_instructor, notice=notice)


@pytest.mark.django_db
def test_failure_record_is_cleared_once_the_address_has_changed(
    site_config, airfield, instructor, student, second_student
):
    flight_date = fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=8)
    with patch(LATE_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
    assert spr_state(instructor).failed_address == "inst@example.com"

    instructor.email = "new@example.com"
    instructor.save()
    # Any write of the record will do; here the refresh on a filed report.
    file_report(instructor, student, flight_date)

    state = spr_state(instructor)
    assert state.failed_address == ""
    assert state.consecutive_failures == 0
    assert state.last_failure_at is None
    assert state.failure_error_class == ""


@pytest.mark.django_db
def test_failure_on_a_new_address_starts_a_fresh_count(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
        instructor.email = "new@example.com"
        instructor.save()

        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert send.call_count == 4
        assert spr_state(instructor).consecutive_failures == 1
        assert spr_state(instructor).failed_address == "new@example.com"

        # Still inside the window: the new address is not held.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert send.call_count == 5


def test_reminder_state_admin_is_read_only_and_keeps_the_address_out_of_the_list(
    instructor, client
):
    from django.contrib import admin

    from instructors.models import SPRReminderState

    state = SPRReminderState.objects.create(instructor=instructor)
    client.force_login(
        Member.objects.create_superuser("root", "root@example.com", "pw")
    )
    pages = "admin:instructors_sprreminderstate"

    assert client.get(reverse(f"{pages}_add")).status_code == 403
    change = client.post(reverse(f"{pages}_change", args=[state.pk]), {})
    assert change.status_code == 403
    delete = client.post(reverse(f"{pages}_delete", args=[state.pk]), {"post": "yes"})
    assert delete.status_code == 403
    listing = client.get(reverse(f"{pages}_changelist"))
    assert listing.status_code == 200
    assert listing.context["cl"].model_admin.get_actions(listing.wsgi_request) == {}
    assert SPRReminderState.objects.filter(pk=state.pk).exists()

    model_admin = admin.site._registry[SPRReminderState]
    assert tuple(model_admin.list_display) == (
        "instructor",
        "consecutive_failures",
        "failure_permanent",
        "failure_error_class",
        "last_failure_at",
    )
    assert model_admin.list_filter[1:] == ("failure_permanent",)
    assert "failed_address" not in model_admin.search_fields


@pytest.mark.django_db
def test_member_with_a_reminder_state_row_can_be_deleted_in_the_admin(
    instructor, client
):
    """The read-only page must not stop the row going with its instructor."""
    from instructors.models import SPRReminderState

    SPRReminderState.objects.create(instructor=instructor)
    client.force_login(
        Member.objects.create_superuser("root", "root@example.com", "pw")
    )
    url = reverse("admin:members_member_delete", args=[instructor.pk])

    assert not client.get(url).context["perms_lacking"]
    response = client.post(url, {"post": "yes"})

    assert response.status_code == 302
    assert not Member.objects.filter(pk=instructor.pk).exists()
    assert not SPRReminderState.objects.exists()


# --------------------------------------------------------------------------
# The notice beside the notification written when a flight lands
# --------------------------------------------------------------------------

LANDED_FLIGHT_NOTIFICATION = "You have an instruction flight to complete a report"


@pytest.mark.django_db
def test_notice_does_not_suppress_the_notification_for_a_landed_flight(
    site_config, airfield, instructor, student, second_student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    landed = Notification.objects.filter(
        user=instructor, message__contains=LANDED_FLIGHT_NOTIFICATION
    )
    assert landed.count() == 1
    call_command("notify_pending_sprs")
    assert active_notice(instructor)
    # The member dismisses the first one; only the notice names the date now.
    landed.update(dismissed=True)

    fly(airfield, instructor, second_student, days_ago=2)

    assert landed.filter(dismissed=False).count() == 1
    assert flight_date.isoformat() not in active_notice(instructor).message
    assert notice_date(flight_date) in active_notice(instructor).message


# --------------------------------------------------------------------------
# Further cases
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_notice_and_email_show_the_most_urgent_of_several_levels(
    site_config, airfield, instructor, student, second_student
):
    fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=25)

    call_command("notify_late_sprs")

    message = active_notice(instructor).message
    assert message.startswith(OVERDUE_URGENCY_EMOJI["FINAL"])
    assert "2 of them outstanding for 7 or more days (FINAL)" in message
    assert mail.outbox[0].subject.startswith("FINAL NOTICE: ")


@pytest.mark.django_db
@pytest.mark.parametrize("obstacle", ["malformed address", "temporary hold"])
def test_pending_run_reminds_the_others_when_one_instructor_cannot_be_emailed(
    site_config, airfield, instructor, other_instructor, student, obstacle
):
    if obstacle == "malformed address":
        write_past_save(instructor, email="not an address")
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)
    if obstacle == "temporary hold":
        args = ["notify_pending_sprs", f"--flight-date={newer.isoformat()}"]
        with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
            for _ in range(3):
                with pytest.raises(CommandError):
                    call_command(*args)

    call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert older.strftime("%B %d, %Y") in mail.outbox[0].subject
    assert notices(instructor).filter(dismissed=False).count() == 1


@pytest.mark.django_db
def test_earlier_pending_reminder_of_another_member_does_not_count(
    site_config, airfield, instructor, other_instructor, student
):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    Notification.objects.create(
        user=other_instructor,
        message=(
            f"You have 1 {PENDING_SPR_NOTIFICATION_FRAGMENT}(s) "
            f"from {flight_date.isoformat()}."
        ),
        url="/instructors/",
    )

    call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["inst@example.com"]]


@pytest.mark.django_db
def test_notice_names_ten_reports_and_counts_the_rest(
    site_config, airfield, instructor
):
    from instructors.spr_reminders import NOTICE_LIST_LIMIT

    assert NOTICE_LIST_LIMIT == 10
    for index in range(12):
        fly(airfield, instructor, make_member(f"s{index:02}"), days_ago=2)

    call_command("notify_pending_sprs")

    message = active_notice(instructor).message
    assert f"12 {NOTICE_FRAGMENT}(s)" in message
    assert message.count(" Member (") == 10
    assert message.endswith(" and 2 more")


@pytest.mark.django_db
@EITHER_COMMAND
def test_run_start_refresh_uses_the_look_back_of_the_run(
    site_config, airfield, instructor, student, second_student, command
):
    fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=20)
    call_command("notify_late_sprs")
    assert f"2 {NOTICE_FRAGMENT}(s)" in active_notice(instructor).message
    date_args = (
        [f"--flight-date={NO_FLIGHTS_DATE}"] if command == "notify_pending_sprs" else []
    )

    call_command(command, "--max-days=14", *date_args)

    message = active_notice(instructor).message
    assert f"1 {NOTICE_FRAGMENT}(s)" in message
    assert "Bob Member" not in message


@pytest.mark.django_db
def test_overdue_instructor_without_email_is_reported_as_in_app_only(
    site_config, airfield, student
):
    no_email = make_member("noemail", "")
    fly(airfield, no_email, student, days_ago=8)

    printed = output_of("notify_late_sprs")
    again = output_of("notify_late_sprs")

    assert "Notified Noemail Member about 1 overdue SPR(s) in-app only" in printed
    assert "Sent overdue SPR notifications to 1 instructor(s)" in printed
    assert "1 instructor(s) already had this reminder" in again
    assert mail.outbox == []
    assert obligations(no_email).get().raised_at is not None


def test_levels_a_record_may_hold_are_the_levels_reminders_use():
    from instructors.models import SPR_OVERDUE_LEVELS
    from instructors.spr_reminders import ESCALATION_ORDER

    assert sorted(SPR_OVERDUE_LEVELS) == sorted(ESCALATION_ORDER)
    assert sorted(OVERDUE_URGENCY_EMOJI) == sorted(ESCALATION_ORDER)
    assert ESCALATION_ORDER[0] == "FINAL" and ESCALATION_ORDER[-1] == "NOTICE"


# --------------------------------------------------------------------------
# A report that is owed again after the notice was retired
# --------------------------------------------------------------------------


@pytest.mark.django_db
@EITHER_COMMAND
def test_report_owed_again_after_the_logsheet_was_revised_gets_a_notice_and_no_email(
    site_config, airfield, instructor, student, command
):
    day = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    assert len(mail.outbox) == 1

    # The logsheet goes back to revision over a run, which retires the notice.
    Logsheet.objects.filter(log_date=day).update(finalized=False)
    call_command(command)
    assert notices(instructor).filter(dismissed=False).count() == 0
    assert spr_state(instructor).notice_id is None

    Logsheet.objects.filter(log_date=day).update(finalized=True)
    call_command(command)

    assert "Alice Member" in active_notice(instructor).message
    assert active_notice(instructor) in get_display_notifications(instructor)
    assert len(mail.outbox) == 1


@pytest.mark.django_db
@EITHER_COMMAND
def test_report_filed_and_then_deleted_gets_a_notice_and_no_email(
    site_config, airfield, instructor, student, command
):
    day = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    file_report(instructor, student, day)
    assert spr_state(instructor).notice_id is None

    InstructionReport.objects.all().delete()
    call_command(command)

    assert "Alice Member" in active_notice(instructor).message
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_flight_removed_and_entered_again_gets_a_notice(
    site_config, airfield, instructor, student, second_student
):
    day = fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")
    flight = Flight.objects.get(pilot=student, instructor=instructor)
    logsheet = flight.logsheet
    flight.delete()
    # Saving any report refreshes the notice, and nothing is outstanding.
    file_report(instructor, second_student, day)
    assert spr_state(instructor).notice_id is None

    Flight.objects.create(
        logsheet=logsheet, pilot=student, instructor=instructor, flight_type="dual"
    )
    call_command("notify_pending_sprs")

    assert "Alice Member" in active_notice(instructor).message
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_report_seen_only_while_the_notice_was_dismissed_still_gets_a_notice(
    site_config, airfield, instructor, student, second_student
):
    done = fly(airfield, instructor, student, days_ago=3)
    fly(airfield, instructor, make_member("carol"), days_ago=3)
    call_command("notify_pending_sprs")
    notices(instructor).update(dismissed=True)

    fly(airfield, instructor, second_student, days_ago=3)
    # The receiver refreshes while the notice is dismissed: Bob's report is
    # looked at, and is not thereby recorded as shown.
    file_report(instructor, student, done)
    assert not obligations(instructor).filter(student=second_student).exists()

    call_command("notify_late_sprs")

    assert notices(instructor).filter(dismissed=False).count() == 1
    assert "Bob Member" in active_notice(instructor).message
    shown = obligations(instructor).get(student=second_student)
    assert shown.first_noticed_at is not None


@pytest.mark.django_db
def test_looking_for_instructors_to_notice_does_not_query_per_instructor(
    site_config, airfield, student
):
    from django.test.utils import CaptureQueriesContext

    from instructors.spr_reminders import write_notices_for_unnoticed_sprs

    counts = []
    for number in (2, 6):
        for index in range(number):
            name = f"i{index}"
            if not Member.objects.filter(username=name).exists():
                fly(
                    airfield,
                    make_member(name, f"{name}@example.com"),
                    student,
                    days_ago=3,
                )
        assert write_notices_for_unnoticed_sprs() == 0
        # Everybody dismisses: each has to be looked at, and none has a
        # report that was never in a notice.
        Notification.objects.filter(message__contains=NOTICE_FRAGMENT).update(
            dismissed=True
        )
        with CaptureQueriesContext(connection) as queries:
            assert write_notices_for_unnoticed_sprs() == 0
        counts.append(len(queries))

    notices_written = Notification.objects.filter(message__contains=NOTICE_FRAGMENT)
    assert notices_written.count() == 6
    assert not notices_written.filter(dismissed=False).exists()
    assert counts[0] == counts[1], counts


@pytest.mark.django_db
@EITHER_COMMAND
def test_text_based_reminder_beside_a_current_notice_is_dismissed_by_the_next_run(
    site_config, airfield, instructor, student, command
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    call_command("notify_pending_sprs")
    emails = len(mail.outbox)
    # As when the old code was still running somewhere after the upgrade.
    legacy = Notification.objects.create(
        user=instructor, message=EARLIER_OVERDUE_REMINDER, url="/instructors/"
    )

    # No reminder is due, so the notice is only brought up to date.
    call_command(command)

    legacy.refresh_from_db()
    assert legacy.dismissed is True
    assert notices(instructor).filter(dismissed=False).count() == 1
    assert len(mail.outbox) == emails


# --------------------------------------------------------------------------
# Refused recipients: nothing is permanent until the run has ended
# --------------------------------------------------------------------------

COMMAND_DAYS_AND_SEND = pytest.mark.parametrize(
    "command, days_ago, send_path",
    [("notify_late_sprs", 8, LATE_SEND), ("notify_pending_sprs", 2, PENDING_SEND)],
)
UNCONFIRMED = "refused by the mail server and nothing was accepted"


def refused_twice(command, send_path, member, gap=timedelta(hours=13)):
    """Have ``member`` refused by two runs ``gap`` apart; return the second's output.

    The first run fails, with nothing accepted; the second finds the address
    refused before and puts it on the permanent hold.
    """
    with patch(send_path, side_effect=relay_denies):
        with pytest.raises(CommandError):
            call_command(command)
        age_reminder_records(member, gap)
        return output_of(command)


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_single_refused_address_fails_the_run_and_is_held_only_when_refused_again(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    fly(airfield, instructor, student, days_ago=days_ago)

    with patch(send_path, side_effect=relay_denies) as send:
        with pytest.raises(CommandError) as excinfo:
            call_command(command)
        assert f"1 recipient(s) were {UNCONFIRMED}" in str(excinfo.value)
        assert "tried again by the next run" in str(excinfo.value)
        state = spr_state(instructor)
        assert state.failure_permanent is False
        assert state.consecutive_failures == 1
        assert state.failure_error_class == "SMTPRecipientsRefused"
        assert state.first_refused_at == state.last_failure_at

        # The scheduler's retry a moment later proves nothing more.
        with pytest.raises(CommandError):
            call_command(command)
        assert send.call_count == 2
        assert spr_state(instructor).failure_permanent is False

        # The next scheduled run is refused as well: now it is the address.
        age_reminder_records(instructor, timedelta(hours=13))
        printed = output_of(command)
        assert send.call_count == 3
        assert spr_state(instructor).failure_permanent is True
        assert "Put on the permanent hold" in printed
        assert f"Inst Member (pk={instructor.pk})" in printed
        assert "inst@example.com" not in printed

        printed = output_of(command)
        assert send.call_count == 3
        assert "permanent hold" in printed
    assert mail.outbox == []
    assert notices(instructor).count() == 1


@pytest.mark.django_db
def test_refusal_less_than_the_window_after_the_first_is_not_a_repeated_one(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    with patch(LATE_SEND, side_effect=relay_denies):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
        age_reminder_records(instructor, timedelta(hours=11))
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
    assert spr_state(instructor).failure_permanent is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 1)]
)
def test_refusals_with_one_send_unanswered_hold_nobody(
    site_config, airfield, student, command, days_ago
):
    members = [make_member(f"i{n}", f"i{n}@example.com") for n in range(6)]
    for member in members:
        fly(airfield, member, student, days_ago=days_ago)
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs["recipient_list"][0])
        if len(calls) == 6:
            raise TimeoutError("timed out")
        return relay_denies(*args, **kwargs)

    with patch(f"instructors.management.commands.{command}.send_mail", send):
        with pytest.raises(CommandError) as excinfo:
            call_command(command)

    assert f"5 recipient(s) were {UNCONFIRMED}" in str(excinfo.value)
    assert "not accepted for" in str(excinfo.value)
    from instructors.models import SPRReminderState

    assert not SPRReminderState.objects.filter(failure_permanent=True).exists()
    # With the mail server repaired everybody is e-mailed by the next run.
    call_command(command)
    assert len(mail.outbox) == 6


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_refusal_in_a_run_that_had_an_email_accepted_is_held_at_its_end(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    from utils.email import send_mail as real_send_mail

    third = make_member("third", "third@example.com")
    for who in (instructor, other_instructor, third):
        fly(airfield, who, student, days_ago=days_ago)
    seen_during_run = []

    def send(*args, **kwargs):
        seen_during_run.append(spr_state(instructor).failure_permanent)
        if kwargs["recipient_list"] == ["inst@example.com"]:
            return relay_denies(*args, **kwargs)
        return real_send_mail(*args, **kwargs)

    with patch(send_path, side_effect=send):
        printed = output_of(command)

    # Not while the run was going, whichever of the three came first.
    assert seen_during_run == [False, False, False]
    assert spr_state(instructor).failure_permanent is True
    assert sorted(m.to[0] for m in mail.outbox) == [
        "other@example.com",
        "third@example.com",
    ]
    assert "Put on the permanent hold" in printed
    assert "Whether their address is put on hold is decided at the end" in printed


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_malformed_address_is_held_at_once_and_a_refusal_beside_it_is_not(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    broken = make_member_with_stored_email("broken", "not an address")
    for who in (instructor, broken):
        fly(airfield, who, student, days_ago=days_ago)

    with patch(send_path, side_effect=relay_denies) as send:
        out = StringIO()
        with pytest.raises(CommandError) as excinfo:
            call_command(command, stdout=out)
        assert send.call_count == 1

    assert f"1 recipient(s) were {UNCONFIRMED}" in str(excinfo.value)
    assert spr_state(instructor).failure_permanent is False
    state = spr_state(broken)
    assert state.failure_permanent is True
    assert state.failure_error_class == "ValidationError"
    assert state.first_refused_at is None
    printed = out.getvalue()
    assert "their address is not a valid e-mail address" in printed
    assert "failed permanently" not in printed


@pytest.mark.django_db
def test_run_killed_after_refusals_leaves_nobody_on_hold(
    site_config, airfield, instructor, other_instructor, student
):
    from utils.email import send_mail as real_send_mail

    third = make_member("third", "third@example.com")
    fourth = make_member("fourth", "fourth@example.com")
    everybody = (instructor, other_instructor, third, fourth)
    for who in everybody:
        fly(airfield, who, student, days_ago=8)
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs["recipient_list"][0])
        if len(calls) == 1:
            # Accepted: without the kill the refusals below would be held.
            return real_send_mail(*args, **kwargs)
        if len(calls) == 4:
            raise KeyboardInterrupt  # stands for SIGTERM or the job's deadline
        return relay_denies(*args, **kwargs)

    with patch(LATE_SEND, side_effect=send):
        with pytest.raises(KeyboardInterrupt):
            call_command("notify_late_sprs")

    from instructors.models import SPRReminderState

    assert SPRReminderState.objects.filter(consecutive_failures=1).count() == 2
    assert not SPRReminderState.objects.filter(failure_permanent=True).exists()
    # The retry reaches the three who were not e-mailed.
    mail.outbox.clear()
    call_command("notify_late_sprs")
    assert sorted(m.to[0] for m in mail.outbox) == sorted(calls[1:])


@pytest.mark.django_db
def test_three_refused_pending_runs_do_not_stop_the_next_days_attempt(
    site_config, airfield, instructor, student
):
    """The run and its two retries are refused; the hold that follows is short."""
    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=relay_denies) as send:
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
        assert spr_state(instructor).consecutive_failures == 3

        age_reminder_records(instructor, timedelta(hours=23))
        call_command("notify_pending_sprs")

        assert send.call_count == 4
    assert spr_state(instructor).failure_permanent is True


@pytest.mark.django_db
def test_settling_the_refusals_a_second_time_changes_nothing(instructor):
    from instructors.models import SPRReminderState
    from instructors.spr_reminders import ReminderRun, settle_refusals

    now = timezone.now()
    SPRReminderState.objects.create(
        instructor=instructor,
        consecutive_failures=1,
        failed_address="inst@example.com",
        last_failure_at=now,
        first_refused_at=now,
        failure_error_class="SMTPRecipientsRefused",
    )
    run = ReminderRun()
    run.refused[instructor.pk] = "inst@example.com"

    settle_refusals(run)
    assert (run.held, run.unconfirmed) == (set(), {instructor.pk})
    run.accepted = 1
    settle_refusals(run)

    assert (run.held, run.unconfirmed) == (set(), {instructor.pk})
    assert spr_state(instructor).failure_permanent is False
    assert len(run.closing_problems()) == 1


@pytest.mark.django_db
def test_refusal_whose_record_is_about_another_address_is_left_alone(instructor):
    from instructors.models import SPRReminderState
    from instructors.spr_reminders import ReminderRun, settle_refusals

    now = timezone.now()
    SPRReminderState.objects.create(
        instructor=instructor,
        consecutive_failures=1,
        failed_address="new@example.com",
        last_failure_at=now,
        first_refused_at=now - timedelta(days=1),
        failure_error_class="SMTPRecipientsRefused",
    )
    run = ReminderRun()
    run.accepted = 1
    run.refused[instructor.pk] = "inst@example.com"

    settle_refusals(run)

    assert (run.held, run.unconfirmed) == (set(), set())
    assert spr_state(instructor).failure_permanent is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "gap, held",
    [
        (timedelta(days=7), True),
        (timedelta(days=13), True),
        (timedelta(days=15), False),
        (timedelta(days=180), False),
    ],
    ids=["7_days", "13_days", "15_days", "180_days"],
)
@COMMAND_DAYS_AND_SEND
def test_refusal_is_repeated_only_while_the_first_one_is_remembered(
    site_config, airfield, instructor, student, gap, held, command, days_ago, send_path
):
    """A refusal more than twice the permanent hold after the last is a first one."""
    fly(airfield, instructor, student, days_ago=days_ago)

    with patch(send_path, side_effect=relay_denies) as send:
        with pytest.raises(CommandError):
            call_command(command)
        age_reminder_records(instructor, gap)
        if held:
            printed = output_of(command)
            assert "Put on the permanent hold" in printed
        else:
            with pytest.raises(CommandError) as excinfo:
                call_command(command)
            assert f"1 recipient(s) were {UNCONFIRMED}" in str(excinfo.value)
        assert send.call_count == 2

    state = spr_state(instructor)
    assert state.failure_permanent is held
    assert (state.first_refused_at == state.last_failure_at) is not held


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_several_refusals_with_nothing_accepted_hold_nobody_on_the_second_day_either(
    site_config, airfield, student, command, days_ago, send_path
):
    from instructors.models import SPRReminderState

    members = [make_member(f"i{n}", f"i{n}@example.com") for n in range(3)]
    for member in members:
        fly(airfield, member, student, days_ago=days_ago)

    with patch(send_path, side_effect=relay_denies) as send:
        for run_number in (1, 2):
            with pytest.raises(CommandError) as excinfo:
                call_command(command)
            assert f"3 recipient(s) were {UNCONFIRMED}" in str(excinfo.value)
            assert send.call_count == 3 * run_number
            assert not SPRReminderState.objects.filter(failure_permanent=True).exists()
            for member in members:
                age_reminder_records(member, timedelta(hours=24))

    # Each was refused twice, a day apart: alone in its run it would be held.
    for member in members:
        state = spr_state(member)
        assert state.last_failure_at and state.first_refused_at
        assert state.last_failure_at - state.first_refused_at >= timedelta(hours=24)
    # With the mail server repaired everybody is e-mailed by the next run.
    call_command(command)
    assert len(mail.outbox) == 3


def refusing(*addresses):
    """Return a ``send_mail`` stand-in whose server refuses ``addresses`` only."""
    from utils.email import send_mail as real_send_mail

    def send(*args, **kwargs):
        if kwargs["recipient_list"][0] in addresses:
            return relay_denies(*args, **kwargs)
        return real_send_mail(*args, **kwargs)

    return send


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_addresses_held_before_are_held_again_when_nothing_else_is_accepted(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    """Two bad addresses whose holds end together do not fail the daily job."""
    good = make_member("good", "good@example.com")
    bad = (instructor, other_instructor)
    for who in bad:
        fly(airfield, who, student, days_ago=days_ago)
    flown = fly(airfield, good, student, days_ago=days_ago)
    send = refusing("inst@example.com", "other@example.com")

    with patch(send_path, side_effect=send) as sending:
        # Day 1: an e-mail is accepted, so both refusals are held.
        output_of(command)
        assert [m.to for m in mail.outbox] == [["good@example.com"]]
        for who in bad:
            assert spr_state(who).failure_permanent is True

        # Seven days on the holds have ended and nobody else is due.
        file_report(good, student, flown)
        for who in (*bad, good):
            age_reminder_records(who, timedelta(days=7))
        printed = output_of(command)
        assert sending.call_count == 5
        assert len(mail.outbox) == 1
        assert "Put on the permanent hold" in printed
        for who in bad:
            state = spr_state(who)
            assert state.failure_permanent is True
            assert state.last_failure_at is not None
            assert timezone.now() - state.last_failure_at < timedelta(minutes=5)

        # The next day's run attempts neither.
        for who in bad:
            age_reminder_records(who, timedelta(days=1))
        printed = output_of(command)
        assert sending.call_count == 5
        assert "permanent hold" in printed


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_run_killed_after_refusing_an_address_held_before_leaves_it_not_held(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    """What the run knew is lost with it: the next run tries once more."""
    fly(airfield, instructor, student, days_ago=days_ago)
    refused_twice(command, send_path, instructor)
    assert spr_state(instructor).failure_permanent is True
    age_reminder_records(instructor, timedelta(days=7))

    with patch(send_path, side_effect=relay_denies) as send:
        with patch(
            f"instructors.management.commands.{command}.settle_refusals",
            side_effect=KeyboardInterrupt,  # SIGTERM just before the end
        ):
            with pytest.raises(KeyboardInterrupt):
                call_command(command)
        assert send.call_count == 1
        assert spr_state(instructor).failure_permanent is False

        # Tried again by the next run, and held as a repeated refusal.
        printed = output_of(command)
        assert send.call_count == 2
        assert "Put on the permanent hold" in printed
        assert spr_state(instructor).failure_permanent is True


def two_addresses_held_together(airfield, student, bad, days_ago, command):
    """Have both of ``bad`` refused and held by a run that had an e-mail accepted.

    Afterwards the instructor who was sent that e-mail owes nothing more.
    """
    good = make_member("good", "good@example.com")
    for who in bad:
        fly(airfield, who, student, days_ago=days_ago)
    flown = fly(airfield, good, student, days_ago=days_ago)
    output_of(command)
    for who in bad:
        assert spr_state(who).failure_permanent is True
    file_report(good, student, flown)
    return good


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_hold_older_than_the_refusal_memory_does_not_count_as_held_before(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    """Over two weeks on, a relay that refuses everybody must fail the job, not
    quietly put the two addresses back on hold."""
    bad = (instructor, other_instructor)
    with patch(
        send_path, side_effect=refusing("inst@example.com", "other@example.com")
    ):
        good = two_addresses_held_together(airfield, student, bad, days_ago, command)
        for who in (*bad, good):
            age_reminder_records(who, timedelta(days=15))

        with pytest.raises(CommandError, match=UNCONFIRMED):
            call_command(command)

    for who in bad:
        state = spr_state(who)
        assert state.failure_permanent is False
        assert state.first_refused_at == state.last_failure_at


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_address_held_before_does_not_take_a_newly_refused_one_with_it(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    """One hold ends while the server refuses somebody else too, with nothing
    accepted: the first is held again, the second is not, and the run fails.

    The second was refused a day earlier as well, which would hold it if it
    were the only refusal of the run.
    """
    from instructors.models import SPRReminderState

    fly(airfield, instructor, student, days_ago=days_ago)
    refused_twice(command, send_path, instructor)
    assert spr_state(instructor).failure_permanent is True
    age_reminder_records(instructor, timedelta(days=7))
    fly(airfield, other_instructor, student, days_ago=days_ago)
    yesterday = timezone.now() - timedelta(days=1)
    SPRReminderState.objects.update_or_create(
        instructor=other_instructor,
        defaults={
            "consecutive_failures": 1,
            "failed_address": "other@example.com",
            "last_failure_at": yesterday,
            "first_refused_at": yesterday,
            "failure_error_class": "SMTPRecipientsRefused",
        },
    )

    with patch(send_path, side_effect=relay_denies) as send:
        with pytest.raises(CommandError) as failure:
            call_command(command)
        assert send.call_count == 2

    assert f"1 recipient(s) were {UNCONFIRMED}" in str(failure.value)
    assert spr_state(instructor).failure_permanent is True
    assert spr_state(other_instructor).failure_permanent is False


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_resend_to_addresses_on_hold_that_are_refused_again_keeps_them_held(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    """ "Held before" covers an address still inside its hold, not only one
    whose hold has ended."""
    bad = (instructor, other_instructor)
    with patch(
        send_path, side_effect=refusing("inst@example.com", "other@example.com")
    ):
        two_addresses_held_together(airfield, student, bad, days_ago, command)

    with patch(send_path, side_effect=relay_denies) as send:
        printed = output_of(command, "--resend")
        assert send.call_count == 2

    assert "Put on the permanent hold" in printed
    for who in bad:
        assert spr_state(who).failure_permanent is True


def failing_for(error, *addresses):
    """Return a ``send_mail`` stand-in that raises ``error`` for ``addresses`` only."""
    from utils.email import send_mail as real_send_mail

    def send(*args, **kwargs):
        if kwargs["recipient_list"][0] in addresses:
            raise error
        return real_send_mail(*args, **kwargs)

    return send


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
@pytest.mark.parametrize(
    "not_a_refusal", [TimeoutError("timed out"), refused_recipient(451)]
)
def test_failure_that_is_not_a_refusal_leaves_an_address_held_before_as_it_was(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
    not_a_refusal,
):
    """A time-out on the day the holds end says nothing about the addresses:
    the run fails, and their next refusal still holds them again."""
    bad = (instructor, other_instructor)
    addresses = ("inst@example.com", "other@example.com")
    with patch(send_path, side_effect=refusing(*addresses)):
        good = two_addresses_held_together(airfield, student, bad, days_ago, command)
    for who in (*bad, good):
        age_reminder_records(who, timedelta(days=7))
    before = {who.pk: spr_state(who) for who in bad}

    with patch(send_path, side_effect=failing_for(not_a_refusal, *addresses)) as send:
        with pytest.raises(CommandError):
            call_command(command)
        assert send.call_count == 2
    for who in bad:
        state = spr_state(who)
        assert state.failure_permanent is True
        assert state.failure_error_class == "SMTPRecipientsRefused"
        assert state.last_failure_at == before[who.pk].last_failure_at
        assert state.consecutive_failures == before[who.pk].consecutive_failures

    # The next day the server refuses both again, with nothing accepted.
    for who in bad:
        age_reminder_records(who, timedelta(days=1))
    with patch(send_path, side_effect=refusing(*addresses)) as send:
        printed = output_of(command)
        assert send.call_count == 2
    assert "Put on the permanent hold" in printed
    for who in bad:
        assert spr_state(who).failure_permanent is True


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_resend_that_times_out_inside_the_hold_leaves_the_address_held(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    """The failed run says that a rerun needs ``--resend`` for such an
    address, and the next ordinary run does not try it."""
    fly(airfield, instructor, student, days_ago=days_ago)
    refused_twice(command, send_path, instructor)
    before = spr_state(instructor)
    assert before.failure_permanent is True

    with patch(send_path, side_effect=TimeoutError("timed out")) as send:
        with pytest.raises(CommandError) as failure:
            call_command(command, "--resend")
        assert send.call_count == 1
    assert "(an address on a hold only with --resend)" in str(failure.value)
    after = spr_state(instructor)
    assert after.failure_permanent is True
    assert after.last_failure_at == before.last_failure_at
    assert after.consecutive_failures == before.consecutive_failures

    with patch(send_path) as send:
        output_of(command)
        assert send.call_count == 0


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_recipient_error_with_a_4xx_code_is_recorded_under_its_own_name(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    """So that ``settle_refusals``, which goes by the name, cannot hold the
    address for it when another run has refused the same address."""
    from instructors.spr_reminders import ReminderRun, settle_refusals

    fly(airfield, instructor, student, days_ago=days_ago)
    with patch(send_path, side_effect=refused_recipient(451)):
        with pytest.raises(CommandError):
            call_command(command)
    assert spr_state(instructor).failure_error_class == "SMTPRecipientsNotAccepted"

    # A run that had this address refused with a 5xx code just before, and
    # an e-mail accepted, settles only now.
    run = ReminderRun()
    run.accepted = 1
    run.refused[instructor.pk] = "inst@example.com"
    settle_refusals(run)

    assert (run.held, run.unconfirmed) == (set(), set())
    assert spr_state(instructor).failure_permanent is False


@pytest.mark.django_db
def test_address_is_not_listed_as_held_when_the_hold_could_not_be_committed(
    instructor, caplog
):
    """The row is rolled back, so the log must not call the address held."""
    from instructors.models import SPRReminderState
    from instructors.spr_reminders import ReminderRun, settle_refusals

    now = timezone.now()
    SPRReminderState.objects.create(
        instructor=instructor,
        consecutive_failures=1,
        failed_address="inst@example.com",
        last_failure_at=now,
        first_refused_at=now,
        failure_error_class="SMTPRecipientsRefused",
    )
    run = ReminderRun()
    run.accepted = 1
    run.refused[instructor.pk] = "inst@example.com"

    class CommitFails(Exception):
        pass

    real_atomic = transaction.atomic

    class FailingAtomic:
        """``transaction.atomic()`` that raises on leaving the block."""

        def __init__(self, *args, **kwargs):
            self.inner = real_atomic(*args, **kwargs)

        def __enter__(self):
            return self.inner.__enter__()

        def __exit__(self, exc_type, exc, tb):
            self.inner.__exit__(CommitFails, CommitFails(), None)
            raise CommitFails()

    with patch("instructors.spr_reminders.transaction.atomic", FailingAtomic):
        with caplog.at_level("ERROR"), pytest.raises(CommitFails):
            settle_refusals(run)

    assert (run.held, run.unconfirmed) == (set(), set())
    assert spr_state(instructor).failure_permanent is False
    assert "Already put on hold in this settlement (instructor pk(s): none)" in (
        caplog.text
    )


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_subclass_of_the_refusal_error_is_recorded_and_settled_as_a_refusal(
    site_config,
    airfield,
    instructor,
    other_instructor,
    student,
    command,
    days_ago,
    send_path,
):
    from smtplib import SMTPRecipientsRefused

    from instructors.spr_reminders import RECIPIENT_REFUSAL_CLASS
    from utils.email import send_mail as real_send_mail

    class BackendRecipientsRefused(SMTPRecipientsRefused):
        pass

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=days_ago)

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise BackendRecipientsRefused({"inst@example.com": (550, b"unknown")})
        return real_send_mail(*args, **kwargs)

    with patch(send_path, side_effect=send):
        printed = output_of(command)

    state = spr_state(instructor)
    assert state.failure_error_class == RECIPIENT_REFUSAL_CLASS
    assert state.failure_error_class == "SMTPRecipientsRefused"
    assert state.failure_permanent is True
    assert "Put on the permanent hold" in printed
    assert [m.to for m in mail.outbox] == [["other@example.com"]]


@pytest.mark.django_db
def test_refusal_followed_by_another_kind_of_failure_is_left_alone(instructor):
    """Another run has since timed out on the address: not a refusal to settle."""
    from instructors.models import SPRReminderState
    from instructors.spr_reminders import ReminderRun, settle_refusals

    now = timezone.now()
    SPRReminderState.objects.create(
        instructor=instructor,
        consecutive_failures=2,
        failed_address="inst@example.com",
        last_failure_at=now,
        first_refused_at=now - timedelta(days=1),
        failure_error_class="TimeoutError",
    )
    run = ReminderRun()
    run.accepted = 1
    run.refused[instructor.pk] = "inst@example.com"

    settle_refusals(run)

    assert (run.held, run.unconfirmed) == (set(), set())
    assert spr_state(instructor).failure_permanent is False
    assert run.closing_problems() == []


@pytest.mark.django_db
def test_error_while_settling_is_logged_with_the_refusals_left_unsettled(
    instructor, other_instructor, caplog
):
    from django.db import OperationalError

    from instructors.models import SPRReminderState
    from instructors.spr_reminders import ReminderRun, settle_refusals

    now = timezone.now()
    run = ReminderRun()
    run.accepted = 1
    third = make_member("third", "third@example.com")
    everybody = sorted((instructor, other_instructor, third), key=lambda m: m.pk)
    for member in everybody:
        SPRReminderState.objects.create(
            instructor=member,
            consecutive_failures=1,
            failed_address=member.email,
            last_failure_at=now,
            first_refused_at=now,
            failure_error_class="SMTPRecipientsRefused",
        )
        run.refused[member.pk] = member.email
    real_save = SPRReminderState.save
    error_text = "could not serialize"
    saves = []

    def save(self, *args, **kwargs):
        saves.append(self.instructor_id)
        if len(saves) == 2:
            # As a database error that quotes the row would.
            raise OperationalError(f"{error_text} {self.failed_address}")
        return real_save(self, *args, **kwargs)

    with (
        patch.object(SPRReminderState, "save", save),
        caplog.at_level("DEBUG", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(OperationalError):
            settle_refusals(run)

    first, second, last = everybody
    assert run.held == {first.pk}
    assert run.unconfirmed == set()
    assert spr_state(first).failure_permanent is True
    assert spr_state(second).failure_permanent is False
    assert spr_state(last).failure_permanent is False
    (record,) = caplog.records
    logged = record.getMessage()
    assert record.levelname == "ERROR" and record.exc_info is None
    assert "stopped by OperationalError with 2 of 3 not settled" in logged
    assert f"instructor pk(s): {second.pk}, {last.pk})" in logged
    assert (
        f"Already put on hold in this settlement (instructor pk(s): {first.pk})"
        in logged
    )
    assert "summary" not in logged
    assert "Raised at:" in logged and "settle_refusals" in logged
    assert error_text not in logged
    assert not any(member.email in logged for member in everybody)


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_error_while_settling_ends_the_command_with_that_error(
    site_config, airfield, instructor, student, command, days_ago, send_path, caplog
):
    from django.db import OperationalError

    from instructors.models import SPRReminderState

    fly(airfield, instructor, student, days_ago=days_ago)
    real_save = SPRReminderState.save

    def save(self, *args, **kwargs):
        if kwargs.get("update_fields") == ["failure_permanent"]:
            raise OperationalError("connection lost")
        return real_save(self, *args, **kwargs)

    with patch(send_path, side_effect=relay_denies):
        with pytest.raises(CommandError):
            call_command(command)
        age_reminder_records(instructor, timedelta(hours=13))
        with (
            patch.object(SPRReminderState, "save", save),
            caplog.at_level("ERROR", logger=REMINDER_LOGGER),
        ):
            with pytest.raises(OperationalError):
                call_command(command, stdout=StringIO())

    assert spr_state(instructor).failure_permanent is False
    settling = [r.getMessage() for r in caplog.records if "Settling" in r.getMessage()]
    assert len(settling) == 1
    assert f"with 1 of 1 not settled (instructor pk(s): {instructor.pk})" in settling[0]
    assert "example.com" not in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.django_db
def test_permanent_hold_needs_a_refusal_or_an_invalid_address(instructor):
    from django.db import IntegrityError

    from instructors.models import SPRReminderState

    failing = {
        "instructor": instructor,
        "consecutive_failures": 1,
        "failed_address": "inst@example.com",
        "last_failure_at": timezone.now(),
        "failure_permanent": True,
    }
    with pytest.raises(IntegrityError), transaction.atomic():
        SPRReminderState.objects.create(**failing, failure_error_class="OSError")
    with pytest.raises(IntegrityError), transaction.atomic():
        SPRReminderState.objects.create(
            instructor=instructor, first_refused_at=timezone.now()
        )
    SPRReminderState.objects.create(**failing, failure_error_class="ValidationError")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [
        SMTPSenderRefused(550, b"sender refused", "noreply@test.com"),
        SMTPAuthenticationError(535, b"authentication failed"),
        SMTPDataError(554, b"message rejected"),
    ],
    ids=lambda error: type(error).__name__,
)
@COMMAND_DAYS_AND_SEND
def test_5xx_that_is_not_about_the_recipient_fails_the_job_and_holds_nobody(
    site_config, airfield, instructor, student, error, command, days_ago, send_path
):
    fly(airfield, instructor, student, days_ago=days_ago)

    with patch(send_path, side_effect=error) as send:
        with pytest.raises(CommandError) as excinfo:
            call_command(command)
        # Not even when it happens again 13 hours later.
        age_reminder_records(instructor, timedelta(hours=13))
        with pytest.raises(CommandError):
            call_command(command)
        assert send.call_count == 2

    assert "not accepted for" in str(excinfo.value)
    assert UNCONFIRMED not in str(excinfo.value)
    state = spr_state(instructor)
    assert state.failure_error_class == type(error).__name__
    assert state.failure_permanent is False
    assert state.first_refused_at is None


# --------------------------------------------------------------------------
# A mail server that does not answer
# --------------------------------------------------------------------------


def five_instructors(airfield, student, days_ago):
    members = [make_member(f"i{n}", f"i{n}@example.com") for n in range(5)]
    for member in members:
        fly(airfield, member, student, days_ago=days_ago)
    return members


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), ConnectionRefusedError("refused"), OSError("down")],
    ids=lambda error: type(error).__name__,
)
@COMMAND_DAYS_AND_SEND
def test_run_stops_sending_after_three_sends_in_a_row_got_no_answer(
    site_config, airfield, student, error, command, days_ago, send_path, caplog
):
    from instructors.models import SPRReminderState

    members = five_instructors(airfield, student, days_ago)

    out = StringIO()
    with (
        patch(send_path, side_effect=error) as send,
        caplog.at_level("ERROR", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command(command, stdout=out)
        assert send.call_count == 3

    assert "the e-mail to 2 instructor(s) was not attempted" in str(excinfo.value)
    # No strike for those who were not tried, and everybody has the notice.
    assert SPRReminderState.objects.filter(consecutive_failures=1).count() == 3
    assert SPRReminderState.objects.filter(consecutive_failures=0).count() == 2
    for member in members:
        assert notices(member).filter(dismissed=False).count() == 1
    assert out.getvalue().count("the run stopped sending because") == 2
    stopped = [
        r.getMessage() for r in caplog.records if "no further e-mail" in r.getMessage()
    ]
    assert len(stopped) == 1


@pytest.mark.django_db
def test_sends_unanswered_with_an_answered_one_between_do_not_stop_the_run(
    site_config, airfield, student
):
    from utils.email import send_mail as real_send_mail

    five_instructors(airfield, student, days_ago=8)
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs["recipient_list"][0])
        if len(calls) == 3:
            return real_send_mail(*args, **kwargs)
        raise TimeoutError("timed out")

    with patch(LATE_SEND, side_effect=send):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_late_sprs")

    assert len(calls) == 5
    assert "not attempted" not in str(excinfo.value)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [SMTPDataError(451, b"try again later"), SMTPException("no answer code")],
    ids=["an SMTP response", "an SMTP error without a response"],
)
def test_only_failures_without_an_smtp_response_stop_the_run(
    site_config, airfield, student, error
):
    from smtplib import SMTPResponseException

    five_instructors(airfield, student, days_ago=8)

    with patch(LATE_SEND, side_effect=error) as send:
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    answered = isinstance(error, SMTPResponseException)
    assert send.call_count == (5 if answered else 3)


@pytest.mark.django_db
def test_pending_run_that_stopped_sending_attempts_no_older_day_either(
    site_config, airfield, student
):
    five_instructors(airfield, student, days_ago=2)
    older = make_member("older", "older@example.com")
    fly(airfield, older, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=TimeoutError("timed out")) as send:
        with pytest.raises(CommandError) as failure:
            call_command("notify_pending_sprs")
        assert send.call_count == 3

    assert "not attempted" in str(failure.value)
    assert notices(older).count() == 1
    assert obligations(older).get().pending_emailed_at is None


# --------------------------------------------------------------------------
# How long the holds last
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "age, tried", [(timedelta(hours=11), False), (timedelta(hours=13), True)]
)
def test_temporary_hold_ends_when_the_window_has_passed(
    site_config, airfield, instructor, student, age, tried
):
    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
        age_reminder_records(instructor, age)

        if tried:
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
        else:
            call_command("notify_pending_sprs")

        assert send.call_count == (4 if tried else 3)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "gap, count", [(timedelta(hours=11), 2), (timedelta(hours=13), 1)]
)
def test_failure_counts_on_only_within_the_window_of_the_one_before(
    site_config, airfield, instructor, student, gap, count
):
    fly(airfield, instructor, student, days_ago=8)
    with patch(LATE_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
        age_reminder_records(instructor, gap)
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
    assert spr_state(instructor).consecutive_failures == count


@pytest.mark.django_db
def test_three_failed_daily_runs_never_reach_the_temporary_hold(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")) as send:
        for _ in range(4):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")
            age_reminder_records(instructor, timedelta(hours=24))
        assert send.call_count == 4
    assert spr_state(instructor).consecutive_failures == 1


@pytest.mark.django_db
def test_failures_of_the_overdue_command_count_towards_the_pending_hold(
    site_config, airfield, instructor, student, second_student
):
    """One count for both commands; only the pending one holds back for it."""
    fly(airfield, instructor, student, days_ago=8)
    fly(airfield, instructor, second_student, days_ago=1)
    with patch(LATE_SEND, side_effect=SMTPException("server is down")):
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_late_sprs")

    with patch(PENDING_SEND) as send:
        printed = output_of("notify_pending_sprs")

    send.assert_not_called()
    assert "1 instructor(s) were not e-mailed: temporary hold" in printed


@pytest.mark.django_db
def test_hold_texts_say_how_to_have_the_email_attempted():
    from instructors.spr_reminders import HOLD_PERMANENT, HOLD_TEMPORARY, HOLD_TEXT

    assert "--resend" in HOLD_TEXT[HOLD_TEMPORARY]
    assert "--resend" in HOLD_TEXT[HOLD_PERMANENT]
    assert "run scheduled 7 days after" in HOLD_TEXT[HOLD_PERMANENT]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "age, tried",
    [
        (timedelta(days=6, hours=11), False),
        (timedelta(days=6, hours=13), True),
        (timedelta(days=6, hours=23, minutes=59), True),
    ],
)
@COMMAND_DAYS_AND_SEND
def test_permanent_hold_ends_twelve_hours_short_of_seven_days(
    site_config, airfield, instructor, student, age, tried, command, days_ago, send_path
):
    fly(airfield, instructor, student, days_ago=days_ago)
    refused_twice(command, send_path, instructor)
    assert spr_state(instructor).failure_permanent is True

    age_reminder_records(instructor, age)
    with patch(send_path, side_effect=relay_denies) as send:
        call_command(command)
        assert send.call_count == (1 if tried else 0)
    # Refused again by the run that tried: the hold starts anew.
    state = spr_state(instructor)
    assert state.failure_permanent is True
    assert state.last_failure_at is not None
    assert (timezone.now() - state.last_failure_at < timedelta(minutes=5)) is tried


# --------------------------------------------------------------------------
# The lock, the log and the admin list
# --------------------------------------------------------------------------


class connection_failing_once_armed:
    """Stands for the database connection; ``cursor()`` fails once ``armed``."""

    def __init__(self, real):
        self._real = real
        self.armed = False

    def __getattr__(self, name):
        return getattr(self._real, name)

    def cursor(self):
        if self.armed:
            raise RuntimeError("connection gone")
        return self._real.cursor()


@pytest.mark.django_db
def test_lock_that_cannot_be_released_is_logged_without_printing_the_send_error(
    site_config, airfield, instructor, student, caplog
):
    import logging

    from instructors import spr_reminders

    fly(airfield, instructor, student, days_ago=8)
    proxy = connection_failing_once_armed(spr_reminders.connection)

    def send(*args, **kwargs):
        proxy.armed = True
        raise ValueError(f"Invalid address; {kwargs['recipient_list'][0]}")

    with (
        patch.object(spr_reminders, "connection", proxy),
        patch(LATE_SEND, side_effect=send),
        caplog.at_level("WARNING", logger=REMINDER_LOGGER),
    ):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs", stdout=StringIO())

    formatter = logging.Formatter()
    warnings = [formatter.format(r) for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "Could not release the SPR reminder lock" in warnings[0]
    assert f"pk={instructor.pk}" in warnings[0]
    assert "RuntimeError" in warnings[0] and "Raised at:" in warnings[0]
    # Neither the error of the send nor its text, which names the address.
    assert "ValueError" not in warnings[0]
    logged = "\n".join(formatter.format(r) for r in caplog.records)
    assert "inst@example.com" not in logged


@pytest.mark.django_db
def test_reminder_state_admin_lists_failures_first_and_can_filter_on_them(
    instructor, other_instructor, student
):
    from django.contrib import admin
    from django.test import RequestFactory

    from instructors.models import SPRReminderState

    now = timezone.now()
    SPRReminderState.objects.create(instructor=student)
    SPRReminderState.objects.create(
        instructor=instructor,
        consecutive_failures=1,
        failed_address="inst@example.com",
        last_failure_at=now - timedelta(days=1),
        failure_error_class="OSError",
    )
    SPRReminderState.objects.create(
        instructor=other_instructor,
        consecutive_failures=2,
        failed_address="other@example.com",
        last_failure_at=now,
        failure_error_class="OSError",
    )
    SPRReminderState.objects.create(instructor=make_member("quiet"))
    model_admin = admin.site._registry[SPRReminderState]
    superuser = Member.objects.create_superuser(
        username="root", password="x", email="root@example.com"
    )

    def listed(query=""):
        request = RequestFactory().get(f"/admin/instructors/sprreminderstate/{query}")
        request.user = superuser
        changelist = model_admin.get_changelist_instance(request)
        return [row.instructor.username for row in changelist.get_queryset(request)]

    assert listed()[:2] == ["other", "inst"]
    assert sorted(listed()[2:]) == ["alice", "quiet"]
    assert listed("?has_failures=yes") == ["other", "inst"]
    assert sorted(listed("?has_failures=no")) == ["alice", "quiet"]


# --------------------------------------------------------------------------
# Kinds, outcomes and levels that the code does not know
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_delivery_refuses_a_kind_it_does_not_know(instructor, student):
    from instructors.spr_reminders import deliver_spr_reminder

    sends = []
    with pytest.raises(ValueError, match="pendng"):
        deliver_spr_reminder(
            kind="pendng",
            instructor=instructor,
            reports={(student.pk, date(2026, 12, 1)): "FINAL"},
            send_email=sends.append,
        )
    assert sends == []
    assert not obligations(instructor).exists()
    assert not notices(instructor).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "command, days_ago", [("notify_late_sprs", 8), ("notify_pending_sprs", 2)]
)
def test_command_fails_for_an_outcome_it_does_not_know(
    site_config, airfield, instructor, student, command, days_ago
):
    from instructors.spr_reminders import ReminderResult

    fly(airfield, instructor, student, days_ago=days_ago)
    out = StringIO()
    with patch(
        f"instructors.management.commands.{command}.deliver_spr_reminder",
        return_value=ReminderResult("something_new", True),
    ):
        with pytest.raises(CommandError) as excinfo:
            call_command(command, stdout=out)

    assert "1 instructor(s) could not be reminded" in str(excinfo.value)
    assert "Stopped by ValueError" in out.getvalue()
    assert "Notified" not in out.getvalue()
    assert "Sent " not in out.getvalue()


@pytest.mark.parametrize("max_days", [14, 30, 45, 60])
def test_every_level_a_report_can_reach_is_one_a_record_may_hold(max_days):
    from instructors.models import SPR_OVERDUE_LEVELS

    levels = {get_spr_escalation_level(age, max_days) for age in range(7, 61)}
    assert levels <= set(SPR_OVERDUE_LEVELS), levels
    assert None not in levels


# --------------------------------------------------------------------------
# What the output says
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_late_run_with_nothing_overdue_fails_when_a_notice_could_not_be_refreshed(
    site_config, airfield, instructor, student
):
    from instructors import spr_reminders

    fly(airfield, instructor, student, days_ago=2)
    call_command("notify_pending_sprs")

    out = StringIO()
    with patch.object(spr_reminders, "refresh_spr_notice", side_effect=KeyError("x")):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_late_sprs", stdout=out)

    assert "No overdue SPRs found" in out.getvalue()
    assert "The in-app notice of 1 instructor(s) could not be brought" in str(
        excinfo.value
    )


@pytest.mark.django_db
def test_late_run_does_not_count_an_instructor_on_hold_as_sent_to(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    refused_twice("notify_late_sprs", LATE_SEND, instructor)

    printed = output_of("notify_late_sprs")

    assert "Sent overdue SPR notifications" not in printed
    assert "1 instructor(s) were not e-mailed" in printed


@pytest.mark.django_db
def test_late_run_does_not_count_a_refused_instructor_as_sent_to(
    site_config, airfield, instructor, other_instructor, student
):
    from utils.email import send_mail as real_send_mail

    for who in (instructor, other_instructor):
        fly(airfield, who, student, days_ago=8)

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            return relay_denies(*args, **kwargs)
        return real_send_mail(*args, **kwargs)

    with patch(LATE_SEND, side_effect=send):
        printed = output_of("notify_late_sprs")

    assert "Sent overdue SPR notifications to 1 instructor(s)" in printed
    assert "1 instructor(s) were not e-mailed" in printed


@pytest.mark.django_db
@COMMAND_DAYS_AND_SEND
def test_dry_run_names_the_permanent_hold(
    site_config, airfield, instructor, student, command, days_ago, send_path
):
    fly(airfield, instructor, student, days_ago=days_ago)
    refused_twice(command, send_path, instructor)

    printed = output_of(command, "--dry-run")

    assert "in-app only (permanent hold" in printed


@pytest.mark.django_db
def test_pending_dry_run_names_the_temporary_hold(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=2)
    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        for _ in range(3):
            with pytest.raises(CommandError):
                call_command("notify_pending_sprs")

    printed = output_of("notify_pending_sprs", "--dry-run")

    assert "in-app only (temporary hold" in printed


# --------------------------------------------------------------------------
# A pending run reminds the others when one instructor gets no e-mail
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "outcome",
    [
        "email_undeliverable",
        "email_refused",
        "email_not_attempted",
        "email_held_permanent",
        "email_held_temporary",
    ],
)
def test_pending_run_goes_on_to_the_others_for_every_outcome_without_an_email(
    site_config, airfield, instructor, other_instructor, student, outcome
):
    from instructors import spr_reminders
    from instructors.spr_reminders import ReminderResult, deliver_spr_reminder

    assert outcome in {
        spr_reminders.EMAIL_UNDELIVERABLE,
        spr_reminders.EMAIL_REFUSED,
        spr_reminders.EMAIL_NOT_ATTEMPTED,
        spr_reminders.EMAIL_HELD_PERMANENT,
        spr_reminders.EMAIL_HELD_TEMPORARY,
    }
    fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    def deliver(**kwargs):
        if kwargs["instructor"] == instructor:
            return ReminderResult(outcome, True)
        return deliver_spr_reminder(**kwargs)

    with patch(
        "instructors.management.commands.notify_pending_sprs.deliver_spr_reminder",
        side_effect=deliver,
    ):
        printed = output_of("notify_pending_sprs")

    assert "Sent pending SPR reminders to 1 instructor(s)" in printed
    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert older.strftime("%B %d, %Y") in mail.outbox[0].subject


@pytest.mark.django_db
def test_pending_command_rejects_an_outcome_it_cannot_receive(
    site_config, airfield, instructor, student
):
    """``EMAIL_FAILED_EARLIER``: this command reaches each instructor once."""
    from instructors.spr_reminders import EMAIL_FAILED_EARLIER, ReminderResult

    fly(airfield, instructor, student, days_ago=2)

    with patch(
        "instructors.management.commands.notify_pending_sprs.deliver_spr_reminder",
        return_value=ReminderResult(EMAIL_FAILED_EARLIER, True),
    ):
        with pytest.raises(CommandError, match="1 instructor"):
            call_command("notify_pending_sprs")


@pytest.mark.django_db
def test_pending_run_reminds_the_others_when_one_is_on_the_permanent_hold(
    site_config, airfield, instructor, other_instructor, student
):
    fly(airfield, instructor, student, days_ago=2)
    refused_twice("notify_pending_sprs", PENDING_SEND, instructor)
    fly(airfield, other_instructor, student, days_ago=4)

    call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["other@example.com"]]


@pytest.mark.django_db
def test_pending_run_sends_once_to_an_instructor_with_two_days_whose_send_fails(
    site_config, airfield, instructor, other_instructor, student
):
    from utils.email import send_mail as real_send_mail

    fly(airfield, instructor, student, days_ago=1)
    fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=3)

    def send(*args, **kwargs):
        if kwargs["recipient_list"] == ["inst@example.com"]:
            raise SMTPException("server is down")
        return real_send_mail(*args, **kwargs)

    with patch(PENDING_SEND, side_effect=send) as send_mail:
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert send_mail.call_count == 2

    assert [m.to for m in mail.outbox] == [["other@example.com"]]


# --------------------------------------------------------------------------
# When the notice is raised again
# --------------------------------------------------------------------------


@pytest.mark.django_db
def test_resend_writes_a_fresh_notice_after_the_member_dismissed_theirs(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notices(instructor).update(dismissed=True)

    call_command("notify_late_sprs", "--resend")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2
    assert notices(instructor).filter(dismissed=False).count() == 1


@pytest.mark.django_db
def test_level_reached_inside_the_window_is_emailed_and_leaves_a_dismissed_notice(
    site_config, airfield, instructor, student, monkeypatch
):
    fly(airfield, instructor, student, days_ago=13)
    call_command("notify_late_sprs")
    notices(instructor).update(dismissed=True)

    # REMINDER the next day, while the reminder still counts as just raised.
    shift_today(monkeypatch, 1)
    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 1
    assert notices(instructor).get().dismissed is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    "age, raised", [(timedelta(hours=11), False), (timedelta(hours=13), True)]
)
def test_overdue_reminder_without_an_address_is_raised_again_only_after_the_window(
    site_config, airfield, student, age, raised
):
    no_email = make_member("noemail")
    fly(airfield, no_email, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(no_email, age)
    before = active_notice(no_email).created_at

    printed = output_of("notify_late_sprs")

    assert (active_notice(no_email).created_at > before) is raised
    assert ("already had this reminder" in printed) is (not raised)


@pytest.mark.django_db
def test_rerun_that_is_held_back_does_not_move_raised_at(
    site_config, airfield, instructor, student
):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    age_reminder_records(instructor, timedelta(hours=3))
    before = obligations(instructor).get().raised_at

    call_command("notify_late_sprs")

    assert obligations(instructor).get().raised_at == before
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_retry_of_a_failed_overdue_email_after_the_window_raises_the_notice_again(
    site_config, airfield, instructor, student
):
    """Unlike a pending one: the overdue reminder falls due anew by then."""
    fly(airfield, instructor, student, days_ago=8)
    with patch(LATE_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
        notices(instructor).update(dismissed=True)

        # Inside the window it is another attempt at the same reminder.
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")
        assert notices(instructor).filter(dismissed=False).count() == 0

        age_reminder_records(instructor, timedelta(hours=13))
        with pytest.raises(CommandError):
            call_command("notify_late_sprs")

    assert notices(instructor).count() == 2
    assert notices(instructor).filter(dismissed=False).count() == 1


def test_notice_date_has_no_leading_zero():
    from instructors.spr_reminders import _notice_date

    assert _notice_date(date(2026, 12, 1)) == "1 Dec 2026"
    assert _notice_date(date(2026, 1, 21)) == "21 Jan 2026"
