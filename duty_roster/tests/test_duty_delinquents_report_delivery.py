"""Who the duty-delinquency report goes to, and how its delivery is reported
(issue #1306)."""

import smtplib
from datetime import time, timedelta
from io import StringIO

import pytest
from django.core import mail as django_mail
from django.core.mail.backends import locmem
from django.core.management import call_command
from django.core.management.base import CommandError

from logsheet.models import Airfield, Flight, Logsheet
from members.models import Member
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today

SEND_MAIL = "duty_roster.management.commands.report_duty_delinquents.send_mail"
NO_RECIPIENT = "No Member Manager with an active membership status"


REFUSED = smtplib.SMTPRecipientsRefused(
    {"refused@other-club.example": (550, b"mailbox unavailable")}
)


class OneRefusalBackend(locmem.EmailBackend):
    """Delivers to the test outbox, except to the addresses in ``failures``,
    for which sending raises the given error."""

    failures: dict[str, Exception] = {}

    def send_messages(self, messages):
        for message in messages:
            for address in message.to:
                if address in self.failures:
                    raise self.failures[address]
        return super().send_messages(messages)


@pytest.fixture
def refusing_backend(settings):
    settings.EMAIL_BACKEND = f"{__name__}.OneRefusalBackend"
    OneRefusalBackend.failures = {"refused@other-club.example": REFUSED}
    yield OneRefusalBackend
    OneRefusalBackend.failures = {}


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


@pytest.fixture(autouse=True)
def delivering_mail_settings(settings):
    """A developer's .env may turn dev mode on; these tests choose it."""
    settings.EMAIL_DEV_MODE = False
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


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

    # One message each, so that a refusal of one address is seen.
    assert [call["recipient_list"] for call in mail.calls] == [
        ["first@other-club.example"],
        ["second@other-club.example"],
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

    with pytest.raises(CommandError, match="reached 0 of 1 Member Manager"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    output = out.getvalue()
    assert "smtp unreachable" in output
    assert "report sent" not in output.lower()
    assert "accepted for delivery to" not in output
    assert "Job report_duty_delinquents failed" in output
    assert not Notification.objects.exists()


def test_message_the_backend_did_not_accept_fails_the_job(delinquent, monkeypatch):
    make_manager("eligible", "eligible@other-club.example")
    monkeypatch.setattr(SEND_MAIL, MailRecorder(result=0))
    out = StringIO()

    with pytest.raises(CommandError, match="reached 0 of 1 Member Manager"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    assert "accepted for delivery to" not in out.getvalue()
    assert not Notification.objects.exists()


# ---------------------------------------------------------------------------
# The tests below send through utils.email.send_mail and a real backend.
# ---------------------------------------------------------------------------

DEV_MODE = "E-mail dev mode is on"
NOT_DELIVERING = "does not deliver mail"


@pytest.fixture
def dev_mode(settings):
    settings.EMAIL_DEV_MODE = True
    settings.EMAIL_DEV_MODE_REDIRECT_TO = "dev-inbox@elsewhere.example"


@pytest.mark.parametrize("verbosity", ["--verbosity=1", "--verbosity=0"])
def test_dev_mode_sends_the_report_to_nobody(delinquent, dev_mode, verbosity):
    make_manager("eligible", "eligible@other-club.example")

    output = run_report(verbosity)

    assert django_mail.outbox == []
    assert not Notification.objects.exists()
    assert DEV_MODE in output
    assert "accepted for delivery" not in output


def test_dry_run_says_dev_mode_would_stop_the_report(delinquent, dev_mode):
    make_manager("eligible", "eligible@other-club.example")

    output = run_report("--dry-run")

    assert django_mail.outbox == []
    assert DEV_MODE in output
    # It still says who the report is for.
    assert "Would send report to 1 Member Manager(s): Eligible Manager" in output


@pytest.mark.parametrize("backend", ["console", "dummy"])
def test_backend_that_does_not_deliver_is_refused(
    delinquent, settings, capsys, backend
):
    settings.EMAIL_BACKEND = f"django.core.mail.backends.{backend}.EmailBackend"
    make_manager("eligible", "eligible@other-club.example")
    out = StringIO()

    with pytest.raises(CommandError, match=NOT_DELIVERING):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    # The console backend prints to the real stdout, which is the job's log.
    printed = out.getvalue() + capsys.readouterr().out
    assert "dana@other-club.example" not in printed
    assert "Monthly Duty Delinquency Report" not in printed
    assert "accepted for delivery" not in printed
    assert not Notification.objects.exists()


def test_file_backend_is_refused_and_writes_no_report(delinquent, settings, tmp_path):
    settings.EMAIL_BACKEND = "django.core.mail.backends.filebased.EmailBackend"
    settings.EMAIL_FILE_PATH = str(tmp_path)
    make_manager("eligible", "eligible@other-club.example")

    with pytest.raises(CommandError, match=NOT_DELIVERING):
        run_report()

    assert list(tmp_path.iterdir()) == []
    assert not Notification.objects.exists()


def test_dry_run_says_a_backend_that_does_not_deliver_would_be_refused(
    delinquent, settings, capsys
):
    settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    make_manager("eligible", "eligible@other-club.example")

    output = run_report("--dry-run")

    assert NOT_DELIVERING in output
    assert "Would send report to 1 Member Manager(s): Eligible Manager" in output
    assert "dana@other-club.example" not in output + capsys.readouterr().out


def test_refusal_of_one_manager_fails_the_job_and_is_counted(
    delinquent, refusing_backend
):
    accepted = make_manager("accepted", "accepted@other-club.example")
    make_manager("refused", "refused@other-club.example")
    out = StringIO()

    with pytest.raises(CommandError, match="reached 1 of 2 Member Manager"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    assert [m.to for m in django_mail.outbox] == [["accepted@other-club.example"]]
    assert [n.user for n in Notification.objects.all()] == [accepted]
    output = out.getvalue()
    assert "Refused Manager" in output
    assert "accepted for delivery to 2" not in output


def test_retry_after_a_refusal_does_not_send_a_second_copy(
    delinquent, refusing_backend
):
    accepted = make_manager("accepted", "accepted@other-club.example")
    refused = make_manager("refused", "refused@other-club.example")
    with pytest.raises(CommandError):
        run_report()
    refusing_backend.failures = {}

    output = run_report()

    assert [m.to for m in django_mail.outbox] == [
        ["accepted@other-club.example"],
        ["refused@other-club.example"],
    ]
    assert sorted(n.user_id for n in Notification.objects.all()) == sorted(
        [accepted.pk, refused.pk]
    )
    assert "not sent again: Accepted Manager" in output
    assert "accepted for delivery to 1 Member Manager(s): Refused Manager" in output


def test_report_from_an_earlier_month_does_not_stop_this_one(delinquent):
    from django.utils import timezone

    manager = make_manager("eligible", "eligible@other-club.example")
    run_report()
    Notification.objects.update(created_at=timezone.now() - timedelta(days=28))

    run_report()

    assert len(django_mail.outbox) == 2
    assert Notification.objects.filter(user=manager).count() == 2


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_missing_manager_is_what_is_reported_on_a_backend_that_does_not_deliver(
    delinquent, settings, dry_run
):
    settings.EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

    output = run_report(*dry_run)

    assert NO_RECIPIENT in output


@pytest.mark.parametrize(
    "error",
    [REFUSED, OSError("connection timed out"), ValueError("Invalid address")],
    ids=["refused", "oserror", "bad-address"],
)
def test_failure_for_one_manager_does_not_stop_the_others(
    delinquent, refusing_backend, error
):
    first = make_manager("first", "first@other-club.example")
    make_manager("refused", "refused@other-club.example")
    third = make_manager("third", "third@other-club.example")
    refusing_backend.failures = {"refused@other-club.example": error}
    out = StringIO()

    with pytest.raises(CommandError, match="reached 2 of 3 Member Manager"):
        call_command(
            "report_duty_delinquents",
            "--lookback-months=1",
            "--min-flights=1",
            "--min-membership-months=1",
            stdout=out,
        )

    assert [m.to for m in django_mail.outbox] == [
        ["first@other-club.example"],
        ["third@other-club.example"],
    ]
    assert sorted(n.user_id for n in Notification.objects.all()) == sorted(
        [first.pk, third.pk]
    )
    assert "accepted for delivery to 2 Member Manager(s)" in out.getvalue()


def test_retry_that_is_refused_again_counts_the_earlier_delivery(
    delinquent, refusing_backend
):
    make_manager("accepted", "accepted@other-club.example")
    make_manager("refused", "refused@other-club.example")
    with pytest.raises(CommandError):
        run_report()

    with pytest.raises(CommandError, match="reached 1 of 2 Member Manager"):
        run_report()

    assert len(django_mail.outbox) == 1


def test_dry_run_after_a_send_says_who_already_has_the_report(
    delinquent, refusing_backend
):
    make_manager("accepted", "accepted@other-club.example")
    make_manager("refused", "refused@other-club.example")
    with pytest.raises(CommandError):
        run_report()

    output = run_report("--dry-run")

    assert "Would send report to 1 Member Manager(s): Refused Manager" in output
    assert "not sent again: Accepted Manager" in output


def test_run_that_sends_to_nobody_says_why_even_at_verbosity_zero(delinquent):
    make_manager("eligible", "eligible@other-club.example")
    run_report()

    output = run_report("--verbosity=0")

    assert len(django_mail.outbox) == 1
    assert "not sent again: Eligible Manager" in output
    assert "--resend" in output


def test_resend_sends_again_within_the_window(delinquent):
    manager = make_manager("eligible", "eligible@other-club.example")
    run_report()

    output = run_report("--resend")

    assert len(django_mail.outbox) == 2
    assert Notification.objects.filter(user=manager).count() == 2
    assert "accepted for delivery to 1 Member Manager(s)" in output
