"""Who the duty-delinquency report goes to, and how its delivery is reported
(issue #1306)."""

from datetime import time, timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from logsheet.models import Airfield, Flight, Logsheet
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today

SEND_MAIL = "duty_roster.management.commands.report_duty_delinquents.send_mail"
NO_RECIPIENT = "No Member Manager with an active membership status"


class MailRecorder:
    """Stands in for ``send_mail``; records each call's keyword arguments."""

    def __init__(self, result=1, error=None):
        self.calls = []
        self.result = result
        self.error = error

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def mail(monkeypatch):
    recorder = MailRecorder()
    monkeypatch.setattr(SEND_MAIL, recorder)
    return recorder


@pytest.fixture
def delinquent(db):
    """One active member who flew 20 days ago and has done no duty."""
    SiteConfiguration.objects.create(
        club_name="Other Soaring Club",
        domain_name="other-club.example",
        club_abbreviation="OSC",
    )
    today = get_club_today()
    member = Member.objects.create(
        username="delinquent_flyer",
        first_name="Dana",
        last_name="Flyer",
        email="dana@other-club.example",
        membership_status="Full Member",
        joined_club=today - timedelta(days=400),
    )
    logsheet = Logsheet.objects.create(
        log_date=today - timedelta(days=20),
        airfield=Airfield.objects.create(identifier="K306", name="Field 1306"),
        created_by=member,
        finalized=True,
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        launch_time=time(10, 0),
        landing_time=time(10, 20),
    )
    return member


def make_manager(username, email, **extra):
    fields = {
        "first_name": username.title(),
        "last_name": "Manager",
        "membership_status": "Full Member",
        "member_manager": True,
        **extra,
    }
    return Member.objects.create(username=username, email=email, **fields)


def run_report(*extra_args):
    out = StringIO()
    call_command(
        "report_duty_delinquents",
        "--lookback-months=1",
        "--min-flights=1",
        "--min-membership-months=1",
        *extra_args,
        stdout=out,
    )
    return out.getvalue()


def test_no_report_is_sent_when_the_club_has_no_eligible_manager(delinquent, mail):
    output = run_report()

    assert mail.calls == []
    assert not Notification.objects.exists()
    assert NO_RECIPIENT in output
    assert "skylinesoaring" not in output
    assert "report sent" not in output.lower()


def test_dry_run_reports_the_missing_recipient_and_sends_nothing(delinquent, mail):
    output = run_report("--dry-run")

    assert mail.calls == []
    assert not Notification.objects.exists()
    assert NO_RECIPIENT in output
    assert "skylinesoaring" not in output
    # The preview still names the members the report would have covered.
    assert "Dana Flyer" in output


def test_missing_recipient_is_reported_even_at_verbosity_zero(delinquent, mail):
    output = run_report("--verbosity=0")

    assert mail.calls == []
    assert NO_RECIPIENT in output


def test_only_active_managers_with_an_address_receive_the_report(delinquent, mail):
    manager = make_manager("eligible", "eligible@other-club.example")
    make_manager(
        "inactive", "inactive@other-club.example", membership_status="Inactive"
    )
    make_manager("blank", "")
    make_manager("spaces", "   ")
    # An active membership status does not re-enable a disabled account.
    disabled = make_manager("disabled", "disabled@other-club.example")
    disabled.is_active = False
    disabled.save()
    assert disabled.membership_status == "Full Member" and not disabled.is_active
    Member.objects.create(
        username="staff_only",
        email="staff@other-club.example",
        membership_status="Full Member",
        is_staff=True,
        is_superuser=True,
    )

    output = run_report()

    assert [call["recipient_list"] for call in mail.calls] == [
        ["eligible@other-club.example"]
    ]
    assert [n.user for n in Notification.objects.all()] == [manager]
    assert "accepted for delivery to 1 Member Manager(s)" in output


def test_every_eligible_manager_is_addressed_and_notified(delinquent, mail):
    first = make_manager("first", "first@other-club.example")
    second = make_manager("second", "second@other-club.example")

    output = run_report()

    assert [call["recipient_list"] for call in mail.calls] == [
        ["first@other-club.example", "second@other-club.example"]
    ]
    assert list(
        Notification.objects.order_by("user_id").values_list("user", flat=True)
    ) == [
        first.pk,
        second.pk,
    ]
    assert "to 2 Member Manager(s): First Manager, Second Manager" in output


def test_recipient_addresses_are_stripped(delinquent, mail):
    manager = make_manager("eligible", "eligible@other-club.example")
    # Member.save() tidies the address, so write the untidy one directly.
    Member.objects.filter(pk=manager.pk).update(email=" Eligible@Other-Club.example ")

    run_report()

    assert [call["recipient_list"] for call in mail.calls] == [
        ["Eligible@Other-Club.example"]
    ]


def test_notification_failure_stops_the_job_before_any_mail_is_sent(
    delinquent, mail, monkeypatch
):
    make_manager("eligible", "eligible@other-club.example")

    def fail(**kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(Notification.objects, "create", fail)

    with pytest.raises(RuntimeError, match="database unavailable"):
        run_report()

    # Nothing has gone out, so the scheduler's retry cannot send a second copy.
    assert mail.calls == []


def test_dry_run_names_the_recipients_and_sends_nothing(delinquent, mail):
    make_manager("eligible", "eligible@other-club.example")
    make_manager(
        "inactive", "inactive@other-club.example", membership_status="Inactive"
    )

    output = run_report("--dry-run")

    assert mail.calls == []
    assert not Notification.objects.exists()
    assert "Would send report to 1 Member Manager(s): Eligible Manager" in output
    assert "Inactive Manager" not in output


def test_send_failure_fails_the_job_and_is_not_reported_as_sent(
    delinquent, monkeypatch
):
    make_manager("eligible", "eligible@other-club.example")
    monkeypatch.setattr(SEND_MAIL, MailRecorder(error=OSError("smtp unreachable")))
    out = StringIO()

    with pytest.raises(OSError, match="smtp unreachable"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    output = out.getvalue()
    assert "report sent" not in output.lower()
    assert "accepted for delivery to" not in output
    assert "Job report_duty_delinquents failed" in output
    assert not Notification.objects.exists()


def test_message_the_backend_did_not_accept_fails_the_job(delinquent, monkeypatch):
    make_manager("eligible", "eligible@other-club.example")
    monkeypatch.setattr(SEND_MAIL, MailRecorder(result=0))
    out = StringIO()

    with pytest.raises(CommandError, match="was not accepted for delivery"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    assert "accepted for delivery to" not in out.getvalue()
    assert not Notification.objects.exists()
