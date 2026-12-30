"""Delivery rules of the two SPR reminder commands (issue #1313).

Covers ``notify_late_sprs`` and ``notify_pending_sprs``: repeated runs,
escalation and newly outstanding reports, instructors without an e-mail
address, failed sends and their retry, completed reports, separate
instructors and ``--dry-run``.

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
from smtplib import SMTPException
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone

from instructors.models import InstructionReport
from instructors.spr_reminders import overdue_spr_message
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
MOVING_ON = "going on to the next date"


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
    return re.split(r"(?=ℹ️|✅|❌|🔍|🚀)", output)


def assert_only_first_send_was_lost(send, instructors):
    by_email = {member.email: member for member in instructors}
    lost = by_email.pop(send.failed_for)
    assert sorted(m.to[0] for m in mail.outbox) == sorted(by_email)
    assert notices(lost).count() == 0
    for member in by_email.values():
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
    assert notices(instructor).count() == 2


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
    assert notices(instructor).count() == 2


@pytest.mark.django_db
def test_late_run_after_hold_window_reminds_again(
    site_config, airfield, instructor, student
):
    """The hold covers retries and reruns, not the next scheduled run."""
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")
    notices(instructor).update(created_at=timezone.now() - timedelta(hours=13))

    call_command("notify_late_sprs")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2


@pytest.mark.django_db
def test_late_resend_option_sends_again(site_config, airfield, instructor, student):
    fly(airfield, instructor, student, days_ago=8)
    call_command("notify_late_sprs")

    call_command("notify_late_sprs", "--resend")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2


@pytest.mark.django_db
def test_late_legacy_notice_does_not_block_and_both_are_recognised(
    site_config, airfield, instructor, student
):
    """A reminder with the plain link and one with a digest are both dismissed."""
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
    assert new.message == legacy.message
    assert is_overdue_spr_notification_message(new.message)
    assert new.url.startswith("/instructors/")

    # Completing the report dismisses the old and the new reminder alike.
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
    assert is_overdue_spr_notification_message(notices(no_email).get().message)


@pytest.mark.django_db
def test_late_failed_send_is_not_recorded_and_retry_reaches_only_that_instructor(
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
    # The other instructor was still reached; the refused one has no record.
    assert [m.to for m in mail.outbox] == [["other@example.com"]]
    assert notices(instructor).count() == 0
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

    assert notices(instructor).count() == 0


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
    notices(instructor).update(created_at=timezone.now() - age)

    call_command("notify_late_sprs")

    expected = 2 if sent_again else 1
    assert len(mail.outbox) == expected
    assert notices(instructor).count() == expected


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
    assert notices(instructor).count() == 2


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
    assert notices(instructor).count() == 2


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
    # The primary key ties the printed line to the logged traceback.
    assert (
        f"Failed to notify Inst Member (pk={instructor.pk}): SMTPException" in printed
    )
    assert "inst@example.com" not in printed
    assert "mailbox unavailable" not in printed
    logged = [r.getMessage() for r in caplog.records if r.name == REMINDER_LOGGER]
    assert logged == [
        f"SPR overdue reminder e-mail failed for instructor pk={instructor.pk}"
    ]


@pytest.mark.django_db
def test_late_error_outside_the_send_is_reported_with_what_was_left_undone(
    site_config, airfield, instructor, other_instructor, student
):
    """The summary of the run so far is printed before the error propagates."""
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
        with pytest.raises(RuntimeError, match="template is broken"):
            call_command("notify_late_sprs", stdout=out)

    # The first instructor's send failed, the second's e-mail could not be
    # built, the third was never reached: nobody has a reminder.
    assert mail.outbox == []
    assert reminders().count() == 0
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert render.failed_for and render.failed_for in report[0]
    assert "their reminder may not have been sent or recorded" in report[0]
    assert f"Not accepted before that: {names[refused.failed_for]}." in report[0]
    assert "1 instructor(s) were not attempted" in report[0]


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
    assert PENDING_SPR_NOTIFICATION_FRAGMENT in message
    assert flight_date.isoformat() in message


@pytest.mark.django_db
def test_pending_another_flying_day_is_not_suppressed(
    site_config, airfield, instructor, student
):
    older = fly(airfield, instructor, student, days_ago=4)
    newer = fly(airfield, instructor, student, days_ago=2)

    call_command("notify_pending_sprs", f"--flight-date={older.isoformat()}")
    call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2


@pytest.mark.django_db
def test_pending_resend_option_sends_again(site_config, airfield, instructor, student):
    flight_date = fly(airfield, instructor, student, days_ago=2)
    args = ["notify_pending_sprs", f"--flight-date={flight_date.isoformat()}"]
    call_command(*args)

    call_command(*args, "--resend")

    assert len(mail.outbox) == 2
    assert notices(instructor).count() == 2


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
    assert PENDING_SPR_NOTIFICATION_FRAGMENT in message
    assert flight_date.isoformat() in message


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
    assert flight_date.isoformat() in notices(no_email).get().message


@pytest.mark.django_db
def test_pending_failed_send_is_not_recorded_and_retry_reaches_only_that_instructor(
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
    assert notices(instructor).count() == 0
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

    assert notices(instructor).count() == 0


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
def test_pending_default_run_moves_past_a_day_whose_sends_all_fail(
    site_config, airfield, instructor, other_instructor, student
):
    """A day nobody could be reminded for does not hold an older day back."""
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")

        assert "Inst Member" in str(excinfo.value)
        assert newer.isoformat() in str(excinfo.value)
        assert [m.to for m in mail.outbox] == [["other@example.com"]]
        assert older.strftime("%B %d, %Y") in mail.outbox[0].subject
        assert notices(instructor).count() == 0
        assert notices(other_instructor).count() == 1

        # Still refused on the next run: the older day is not reminded twice,
        # and the failure is reported again.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")

    assert len(mail.outbox) == 1
    assert notices(instructor).count() == 0
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_pending_default_run_moves_past_a_day_with_only_failures_left(
    site_config, airfield, instructor, other_instructor, student
):
    """Somebody reminded for the day on an earlier run does not end this one."""
    third = make_member("third", "third@example.com")
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, third, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        # First run: the newer day reaches one of its two instructors.
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")
        assert [m.to for m in mail.outbox] == [["third@example.com"]]

        # Second run: only the failing send is left there, so it moves on.
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs")

    assert newer.isoformat() in str(excinfo.value)
    assert [m.to for m in mail.outbox] == [
        ["third@example.com"],
        ["other@example.com"],
    ]
    assert notices(instructor).count() == 0
    assert notices(third).count() == 1
    assert notices(other_instructor).count() == 1


@pytest.mark.django_db
def test_pending_resend_never_moves_on_to_an_older_day(
    site_config, airfield, instructor, other_instructor, student
):
    """``--resend`` repeats one day's reminders, not every day's in turn."""
    fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)
    call_command("notify_pending_sprs", f"--flight-date={older.isoformat()}")
    assert [m.to for m in mail.outbox] == [["other@example.com"]]

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs", "--resend")

    assert len(mail.outbox) == 1
    assert notices(other_instructor).count() == 1
    assert notices(instructor).count() == 0


@pytest.mark.django_db
def test_pending_default_run_stops_at_a_day_that_reminded_somebody(
    site_config, airfield, instructor, other_instructor, student
):
    """One failed send on a day that reached somebody else ends the run there."""
    third = make_member("third", "third@example.com")
    fly(airfield, instructor, student, days_ago=2)
    fly(airfield, third, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["third@example.com"]]
    assert notices(other_instructor).count() == 0


@pytest.mark.django_db
def test_pending_explicit_date_does_not_move_to_another_day(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")

    assert mail.outbox == []
    assert reminders().count() == 0


@pytest.mark.django_db
def test_pending_resend_without_a_date_repeats_the_newest_day_only(
    site_config, airfield, instructor, other_instructor, student
):
    """A newest day already fully reminded is still the day ``--resend`` takes."""
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)
    call_command("notify_pending_sprs", f"--flight-date={newer.isoformat()}")
    assert [m.to for m in mail.outbox] == [["inst@example.com"]]

    call_command("notify_pending_sprs", "--resend")

    assert [m.to for m in mail.outbox] == [["inst@example.com"]] * 2
    assert notices(instructor).count() == 2
    assert notices(other_instructor).count() == 0


@pytest.mark.django_db
def test_pending_every_day_failing_is_reported_in_full_and_recovers_newest_first(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)
    out = StringIO()

    with patch(PENDING_SEND, side_effect=SMTPException("server is down")):
        with pytest.raises(CommandError) as excinfo:
            call_command("notify_pending_sprs", stdout=out)

    assert f"Inst Member ({newer})" in str(excinfo.value)
    assert f"Other Member ({older})" in str(excinfo.value)
    assert reminders().count() == 0
    # Said after the newer day, which the older one follows, and not after
    # the older day, which nothing follows.
    assert out.getvalue().count(MOVING_ON) == 1
    assert out.getvalue().count("Nobody could be reminded for") == 2

    # With mail working again a run handles one day, the newest.
    call_command("notify_pending_sprs")

    assert [m.to for m in mail.outbox] == [["inst@example.com"]]
    assert notices(instructor).count() == 1
    assert notices(other_instructor).count() == 0


@pytest.mark.django_db
def test_pending_in_app_only_reminder_keeps_the_run_on_its_day(
    site_config, airfield, instructor, other_instructor, student
):
    """An in-app notice counts as reminding somebody, beside a failed send."""
    no_email = make_member("noemail", "")
    fly(airfield, instructor, student, days_ago=2)
    fly(airfield, no_email, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)
    out = StringIO()

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command("notify_pending_sprs", stdout=out)

    assert mail.outbox == []
    assert notices(no_email).count() == 1
    assert notices(instructor).count() == 0
    assert notices(other_instructor).count() == 0
    assert MOVING_ON not in out.getvalue()


@pytest.mark.django_db
def test_pending_explicit_date_run_does_not_say_it_goes_on(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)
    out = StringIO()

    with patch(PENDING_SEND, side_effect=refuse("inst@example.com")):
        with pytest.raises(CommandError):
            call_command(
                "notify_pending_sprs",
                f"--flight-date={newer.isoformat()}",
                stdout=out,
            )

    assert f"Nobody could be reminded for {newer}" in out.getvalue()
    assert MOVING_ON not in out.getvalue()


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
    # The primary key ties the printed line to the logged traceback.
    assert (
        f"Failed to notify Inst Member (pk={instructor.pk}): SMTPException" in printed
    )
    assert "inst@example.com" not in printed
    assert "mailbox unavailable" not in printed
    logged = [r.getMessage() for r in caplog.records if r.name == REMINDER_LOGGER]
    assert logged == [
        f"SPR pending reminder e-mail failed for instructor pk={instructor.pk} "
        f"(flight date {flight_date})"
    ]


@pytest.mark.django_db
def test_pending_error_outside_the_send_is_reported_with_what_was_left_undone(
    site_config, airfield, instructor, other_instructor, student
):
    """The summary of the run so far is printed before the error propagates."""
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
        with pytest.raises(RuntimeError, match="template is broken"):
            call_command("notify_pending_sprs", stdout=out)

    assert mail.outbox == []
    assert reminders().count() == 0
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert render.failed_for and render.failed_for in report[0]
    assert (
        f"Not accepted before that: {names[refused.failed_for]} ({flight_date})."
        in report[0]
    )
    assert "their reminder may not have been sent or recorded" in report[0]
    assert "1 instructor(s) were not attempted" in report[0]


@pytest.mark.django_db
def test_pending_error_on_a_later_date_reports_the_earlier_dates_failures(
    site_config, airfield, instructor, other_instructor, student
):
    """A send refused on the first date is still named when the second stops."""
    newer = fly(airfield, instructor, student, days_ago=2)
    older = fly(airfield, other_instructor, student, days_ago=4)

    # The first date's only send is refused, so the run goes on to the older
    # date, where building the e-mail fails.
    render = render_failing_for_second_instructor()
    out = StringIO()
    with (
        patch(PENDING_SEND, side_effect=refuse("inst@example.com")),
        patch(PENDING_RENDER, side_effect=render),
    ):
        with pytest.raises(RuntimeError, match="template is broken"):
            call_command("notify_pending_sprs", stdout=out)

    assert render.failed_for == "Other Member"
    assert mail.outbox == []
    assert reminders().count() == 0
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert f"while reminding Other Member about {older}" in report[0]
    assert "their reminder may not have been sent or recorded" in report[0]
    assert report[0].count(f"Inst Member ({newer})") == 1
    assert f"Not accepted before that: Inst Member ({newer})." in report[0]
    assert f"0 instructor(s) were not attempted for {older}" in report[0]
    assert "no further date was tried" in report[0]


@pytest.mark.django_db
def test_pending_error_while_looking_for_the_next_date_reports_the_failures(
    site_config, airfield, instructor, other_instructor, student
):
    newer = fly(airfield, instructor, student, days_ago=2)
    fly(airfield, other_instructor, student, days_ago=4)

    from instructors.utils import get_pending_sprs_for_date

    lookups = []

    def lookup_failing_on_second_date(flight_date, *args, **kwargs):
        lookups.append(flight_date)
        if len(lookups) == 2:
            raise RuntimeError("database went away")
        return get_pending_sprs_for_date(flight_date, *args, **kwargs)

    out = StringIO()
    with (
        patch(PENDING_SEND, side_effect=SMTPException("server is down")),
        patch(PENDING_LOOKUP, side_effect=lookup_failing_on_second_date),
    ):
        with pytest.raises(RuntimeError, match="database went away"):
            call_command("notify_pending_sprs", stdout=out)

    assert mail.outbox == []
    assert reminders().count() == 0
    report = [line for line in log_lines(out.getvalue()) if "Stopped" in line]
    assert len(report) == 1
    assert (
        f"Stopped by RuntimeError while looking for the next date after {newer}. "
        f"Not accepted before that: Inst Member ({newer})" in report[0]
    )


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
        assert notices(instructor).count() == 0
    else:
        assert len(mail.outbox) == 1
        assert mail.outbox[0].subject.startswith(expected_subject_prefix)
        assert notices(instructor).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("max_days", [6, 0, -5])
def test_late_look_back_below_seven_days_is_refused(
    site_config, airfield, instructor, student, max_days
):
    """No report is overdue before 7 days, so such a run could find nothing."""
    fly(airfield, instructor, student, days_ago=8)

    with pytest.raises(CommandError, match="--max-days must be 7 or more") as raised:
        output_of("notify_late_sprs", f"--max-days={max_days}")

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
    assert notices(instructor).count() == (1 if overdue else 0)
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
        message=overdue_spr_message("NOTICE", 1),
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
        message=overdue_spr_message("NOTICE", 1),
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
        user=instructor, message=overdue_spr_message("NOTICE", 1), url="/instructors/"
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
    """Only the check is guarded, and only a reminder calls for it."""
    other = Notification.objects.create(user=instructor, message="Something else")

    # Patched where ``get_display_notifications`` imports it at call time.
    with patch("instructors.utils.get_instructor_has_overdue_sprs") as overdue_check:
        shown = get_display_notifications(instructor)

    overdue_check.assert_not_called()
    assert shown == [other]


@pytest.mark.django_db
def test_display_error_outside_the_overdue_check_is_not_swallowed(
    site_config, instructor
):
    Notification.objects.create(
        user=instructor, message=overdue_spr_message("NOTICE", 1), url="/instructors/"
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
        if "dismiss_stale_overdue_spr_notifications failed" in r.getMessage()
    ]
    assert f"instructor {instructor.pk}" in record.getMessage()
    assert f"report {report.pk}" in record.getMessage()


@pytest.mark.django_db
def test_database_error_in_the_overdue_check_leaves_the_callers_transaction_usable(
    site_config, instructor, caplog
):
    reminder = Notification.objects.create(
        user=instructor, message=overdue_spr_message("NOTICE", 1), url="/instructors/"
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
def test_report_filed_with_an_invalid_club_timezone_is_saved_and_the_failure_named(
    site_config, airfield, instructor, student, caplog
):
    log_date = fly(airfield, instructor, student, days_ago=8)
    reminder = Notification.objects.create(
        user=instructor, message=overdue_spr_message("NOTICE", 1), url="/instructors/"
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
        if "dismiss_stale_overdue_spr_notifications failed" in r.getMessage()
    ]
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


def test_overdue_notification_text_is_the_text_already_stored():
    """The in-app text states no duration and is recognised by its wording.

    Rows written by earlier versions carry exactly this text, so it must
    stay recognisable.
    """
    assert (
        overdue_spr_message("NOTICE", 1)
        == "📌 You have 1 overdue Student Progress Report(s)"
    )
    assert not DURATION_AS_OVERDUE.search(overdue_spr_message("FINAL", 3))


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
    """Return the ``schedule`` of the notify_late_sprs CronJob in a manifest.

    The file is read as text, since the template is not YAML until rendered:
    it is split into its documents and the one whose container runs
    ``notify_late_sprs`` is searched.
    """
    documents = re.split(r"(?m)^---\s*$", (REPO_ROOT / relative_path).read_text())
    (document,) = [d for d in documents if re.search(r"(?m)^\s*- notify_late_sprs$", d)]
    (schedule,) = re.findall(r'(?m)^  schedule: "([^"]*)"', document)
    return schedule


def late_spr_systemd_calendar(relative_path):
    """Return the ``calendar`` of the notify_late_sprs entry of a job list."""
    text = (REPO_ROOT / relative_path).read_text()
    (entry,) = re.findall(
        r"(?m)^  - name: notify-late-sprs\n((?:    .*\n)+)",
        text,
    )
    assert re.search(r"(?m)^    command: notify_late_sprs$", entry)
    # One entry in all runs the command, whatever the others are named.
    assert len(re.findall(r"(?m)^\s*command:\s*notify_late_sprs\b", text)) == 1
    (calendar,) = re.findall(r'(?m)^    calendar: "([^"]*)"', entry)
    return calendar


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
    "read, relative_path, pattern",
    [
        (late_spr_cron_schedule, "k8s-cronjobs.yaml", WEEKLY_CRON),
        (
            late_spr_cron_schedule,
            "infrastructure/ansible/roles/gke-deploy/templates/k8s-cronjobs.yml.j2",
            WEEKLY_CRON,
        ),
        (
            late_spr_systemd_calendar,
            "infrastructure/ansible/roles/m2s-app/defaults/main.yml",
            WEEKLY_CALENDAR,
        ),
    ],
)
def test_reminder_interval_matches_the_schedule_of_every_deployment(
    read, relative_path, pattern
):
    """FINAL lands on the last run only while the job runs once a week."""
    schedule = read(relative_path)

    assert pattern.fullmatch(schedule), (relative_path, schedule)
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
