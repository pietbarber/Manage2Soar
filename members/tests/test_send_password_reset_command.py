"""Issue #425: ``manage.py send_password_reset`` e-mails reset links from the shell."""

import re
import smtplib
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core import mail
from django.core.mail.backends import locmem
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from members.forms import DirectRecipientPasswordResetForm
from members.management.commands.send_password_reset import Command
from members.models import Member
from siteconfig.models import SiteConfiguration

COMMAND_MODULE = "members.management.commands.send_password_reset"
LOCMEM_BACKEND = "django.core.mail.backends.locmem.EmailBackend"


class OutboxBackend(locmem.EmailBackend):
    """Stand-in for a real mail server: collects messages in ``mail.outbox``.

    The command treats Django's own in-memory backend as one that does not
    deliver. This subclass lives at a different dotted path, so the command
    sees it as a delivering backend while the tests can still read the outbox.
    """


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_DEV_MODE=True,
    EMAIL_DEV_MODE_REDIRECT_TO="qa@example.com",
)
def test_password_reset_form_redirects_through_email_wrapper(mailoutbox):
    form = DirectRecipientPasswordResetForm()
    form.send_mail(
        "registration/password_reset_subject.txt",
        "registration/password_reset_email.txt",
        {
            "user": SimpleNamespace(username="member"),
            "protocol": "https",
            "domain": "club.example.com",
            "uid": "test-uid",
            "token": "test-token",
            "site_name": "Test Club",
        },
        "club@example.com",
        "member@example.com",
    )

    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["qa@example.com"]
    assert "[DEV MODE]" in mailoutbox[0].subject
    assert "member@example.com" in mailoutbox[0].subject
    assert mailoutbox[0].from_email == "noreply@example.com"


@pytest.fixture(autouse=True)
def delivering_backend(settings):
    settings.EMAIL_BACKEND = f"{__name__}.OutboxBackend"
    settings.EMAIL_DEV_MODE = False


@pytest.fixture
def site_config(db):
    config = SiteConfiguration.objects.first()
    if not config:
        config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            club_abbreviation="TSC",
            domain_name="test.example.com",
        )
    config.canonical_url = "https://club.example.org"
    config.save()
    return config


def _member(username, email, **extra):
    return Member.objects.create_user(
        username=username,
        email=email,
        password="oldpassword",
        membership_status="Full Member",
        **extra,
    )


class _Result:
    def __init__(self):
        self.out = StringIO()
        self.err = StringIO()
        self.error = None

    @property
    def stdout(self):
        return self.out.getvalue()

    @property
    def stderr(self):
        return self.err.getvalue()


def _run(*args):
    """Run the command, capturing both streams and any ``CommandError``."""
    result = _Result()
    try:
        call_command("send_password_reset", *args, stdout=result.out, stderr=result.err)
    except CommandError as exc:
        result.error = str(exc)
    return result


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_sends_the_standard_reset_email_to_a_member(site_config):
    _member("piet", "piet@example.com")

    result = _run("piet@example.com")

    assert result.error is None
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ["piet@example.com"]
    assert message.subject == "Password reset - club.example.org"
    assert "https://club.example.org/reset/" in message.body
    # Text unique to the project's own template, not Django's stock one.
    assert "Your Username" in message.body
    html_body = str(message.alternatives[0][0])
    assert "https://club.example.org/reset/" in html_body
    assert "Sent a password reset link to piet@example.com" in result.stdout
    assert "1 sent, 0 not sent" in result.stdout


@pytest.mark.django_db
def test_emailed_link_opens_the_set_password_page(client, site_config):
    _member("piet", "piet@example.com")

    _run("piet@example.com")

    path = re.search(
        r"https://club\.example\.org(/reset/[^\s\"<]+)", str(mail.outbox[0].body)
    )
    assert path is not None
    response = client.get(path.group(1), follow=True)
    assert response.status_code == 200
    assert response.context["validlink"] is True


@pytest.mark.django_db
def test_sends_to_every_address_given(site_config):
    _member("piet", "piet@example.com")
    _member("chris", "chris@example.com")

    result = _run("piet@example.com", "chris@example.com")

    assert result.error is None
    assert sorted(m.to[0] for m in mail.outbox) == [
        "chris@example.com",
        "piet@example.com",
    ]
    # Each message is that member's own: it names their username.
    for message in mail.outbox:
        assert message.to[0].split("@")[0] in str(message.body)
    assert "2 sent, 0 not sent" in result.stdout


@pytest.mark.django_db
def test_member_without_a_usable_password_still_gets_a_link(site_config):
    member = _member("oauthonly", "oauthonly@example.com")
    member.set_unusable_password()
    member.save(update_fields=["password"])

    _run("oauthonly@example.com")

    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_sending_a_link_does_not_change_the_password(site_config):
    member = _member("piet", "piet@example.com")

    _run("piet@example.com")

    assert len(mail.outbox) == 1
    member.refresh_from_db()
    assert member.check_password("oldpassword")


@pytest.mark.django_db
def test_link_keeps_the_scheme_and_port_of_the_site_address(site_config):
    site_config.canonical_url = "https://club.example.org:8443"
    site_config.save()
    _member("piet", "piet@example.com")

    _run("piet@example.com")

    assert "https://club.example.org:8443/reset/" in mail.outbox[0].body


@pytest.mark.django_db
def test_repeated_address_is_only_emailed_once(site_config):
    _member("piet", "piet@example.com")

    result = _run("piet@example.com", " PIET@example.com ")

    assert len(mail.outbox) == 1
    assert "Ignoring repeated address PIET@example.com" in result.stdout
    assert "1 sent, 0 not sent" in result.stdout


@pytest.mark.django_db
def test_dry_run_sends_nothing_and_says_who_would_be_emailed(site_config):
    _member("piet", "piet@example.com")

    result = _run("--dry-run", "piet@example.com")

    assert result.error is None
    assert mail.outbox == []
    assert "Would send a password reset link to piet@example.com" in result.stdout
    assert "1 would be sent, 0 not sent" in result.stdout


# ---------------------------------------------------------------------------
# Addresses that are skipped
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_unknown_address_is_reported_and_the_rest_are_still_sent(site_config):
    _member("piet", "piet@example.com")

    result = _run("ghost@example.com", "piet@example.com")

    assert [m.to[0] for m in mail.outbox] == ["piet@example.com"]
    assert "Not sent to ghost@example.com: no account has this address" in result.stderr
    assert "1 sent, 1 not sent" in result.stdout
    assert result.error is not None
    assert "ghost@example.com" in result.error
    assert "piet@example.com" not in result.error


@pytest.mark.django_db
def test_inactive_member_is_not_sent_a_link(site_config):
    _member("gone", "gone@example.com", is_active=False)

    result = _run("gone@example.com")

    assert mail.outbox == []
    assert "Not sent to gone@example.com: the account is inactive" in result.stderr
    assert result.error is not None


@pytest.mark.django_db
def test_address_matching_two_accounts_is_not_sent_a_link(site_config, monkeypatch):
    """The unique index forbids this once migration 0060 is applied; a tenant
    database that has not finished that migration can still hold duplicates,
    and the reset form refuses them. Simulated by patching ``email_matches``.
    As on the web form, an inactive account sharing the address counts."""
    first = _member("first", "first@example.com")
    second = _member("second", "second@example.com", is_active=False)
    monkeypatch.setattr(
        f"{COMMAND_MODULE}.email_matches",
        lambda queryset, email: queryset.filter(pk__in=[first.pk, second.pk]),
    )

    result = _run("shared@example.com")

    assert mail.outbox == []
    assert (
        "Not sent to shared@example.com: 2 accounts share this address" in result.stderr
    )
    assert str(first.pk) in result.stderr and str(second.pk) in result.stderr
    assert result.error is not None


@pytest.mark.django_db
def test_malformed_address_is_reported(site_config):
    result = _run("not-an-address")

    assert mail.outbox == []
    assert "Not sent to not-an-address: not a valid e-mail address" in result.stderr
    assert result.error is not None


@pytest.mark.django_db
def test_dry_run_still_fails_when_an_address_would_be_skipped(site_config):
    result = _run("--dry-run", "ghost@example.com")

    assert mail.outbox == []
    assert "0 would be sent, 1 not sent" in result.stdout
    assert result.error is not None


def test_an_address_is_required():
    with pytest.raises(CommandError):
        call_command("send_password_reset")


# ---------------------------------------------------------------------------
# A send that fails part-way through a batch
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_send_failure_is_reported_and_the_rest_are_still_sent(site_config, monkeypatch):
    _member("one", "one@example.com")
    _member("two", "two@example.com")
    _member("three", "three@example.com")
    calls = []

    def flaky_send(self, *args, **kwargs):
        calls.append(self.to[0])
        if len(calls) == 2:
            raise OSError("relay unreachable")
        mail.outbox.append(self)
        return 1

    monkeypatch.setattr("members.forms.EmailMultiAlternatives.send", flaky_send)

    result = _run("one@example.com", "two@example.com", "three@example.com")

    assert calls == ["one@example.com", "two@example.com", "three@example.com"]
    assert [m.to[0] for m in mail.outbox] == ["one@example.com", "three@example.com"]
    assert "Sent a password reset link to one@example.com" in result.stdout
    assert "Sent a password reset link to two@example.com" not in result.stdout
    assert "Sent a password reset link to three@example.com" in result.stdout
    assert (
        "Not sent to two@example.com: could not be sent (OSError: relay unreachable)"
        in result.stderr
    )
    assert "2 sent, 1 not sent" in result.stdout
    assert result.error is not None
    assert "two@example.com" in result.error
    assert "one@example.com" not in result.error


@pytest.mark.django_db
def test_a_message_the_backend_did_not_accept_is_not_reported_as_sent(
    site_config, monkeypatch
):
    """A backend can return 0 without raising; that is not a sent message."""
    _member("one", "one@example.com")
    _member("two", "two@example.com")
    _member("three", "three@example.com")
    calls = []

    def send(self, *args, **kwargs):
        calls.append(self.to[0])
        if len(calls) == 2:
            return 0
        mail.outbox.append(self)
        return 1

    monkeypatch.setattr("members.forms.EmailMultiAlternatives.send", send)

    result = _run("one@example.com", "two@example.com", "three@example.com")

    assert calls == ["one@example.com", "two@example.com", "three@example.com"]
    assert "Sent a password reset link to one@example.com" in result.stdout
    assert "Sent a password reset link to two@example.com" not in result.stdout
    assert "Sent a password reset link to three@example.com" in result.stdout
    assert (
        "Not sent to two@example.com: the e-mail backend did not accept the message"
        in result.stderr
    )
    assert "2 sent, 1 not sent" in result.stdout
    assert result.error is not None
    assert "two@example.com" in result.error
    assert "one@example.com" not in result.error


# ---------------------------------------------------------------------------
# What the operator is told before anything is sent
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
def test_reports_the_link_address_and_email_backend_up_front(site_config, dry_run):
    _member("piet", "piet@example.com")

    result = _run(*(["--dry-run"] if dry_run else []), "piet@example.com")

    assert "Links will point to: https://club.example.org" in result.stdout
    assert "OutboxBackend" in result.stdout
    assert "Warning" not in result.stderr


def _use_local_site_address(site_config, settings, url="http://127.0.0.1:8001"):
    settings.SITE_URL = url
    # update() rather than save(): the model refuses a blank domain_name, but
    # a loopback SITE_URL is only returned when canonical_url and domain_name
    # are both empty.
    SiteConfiguration.objects.filter(pk=site_config.pk).update(
        canonical_url="", domain_name=""
    )


# --- a backend that does not deliver ---------------------------------------


NON_DELIVERING_BACKENDS = [
    LOCMEM_BACKEND,
    "django.core.mail.backends.console.EmailBackend",
    "django.core.mail.backends.dummy.EmailBackend",
    "django.core.mail.backends.filebased.EmailBackend",
]
TEST_INSTANCE_FLAG = "--allow-non-delivering-backend"


@pytest.mark.django_db
@pytest.mark.parametrize("backend", NON_DELIVERING_BACKENDS)
def test_refuses_a_non_delivering_backend_before_building_any_link(
    site_config, settings, tmp_path, capsys, monkeypatch, backend
):
    """The console and file backends would write live reset links out."""
    settings.EMAIL_BACKEND = backend
    settings.EMAIL_FILE_PATH = str(tmp_path)
    _member("piet", "piet@example.com")
    built = []
    monkeypatch.setattr(
        "members.forms.DirectRecipientPasswordResetForm.send_mail",
        lambda self, *args, **kwargs: built.append(args),
    )

    result = _run("piet@example.com")

    assert result.error is not None
    assert result.error.startswith("Nothing was sent")
    assert "does not deliver" in result.error
    assert "--dry-run" in result.error
    assert TEST_INSTANCE_FLAG in result.error
    assert built == []
    assert mail.outbox == []
    assert list(tmp_path.iterdir()) == []
    everything = result.stdout + result.stderr + "".join(capsys.readouterr())
    assert "/reset/" not in everything
    assert "piet@example.com" not in everything


@pytest.mark.django_db
@pytest.mark.parametrize("backend", NON_DELIVERING_BACKENDS)
def test_test_instance_flag_hands_messages_to_a_non_delivering_backend(
    site_config, settings, tmp_path, backend
):
    settings.EMAIL_BACKEND = backend
    settings.EMAIL_FILE_PATH = str(tmp_path)
    _member("piet", "piet@example.com")

    result = _run(TEST_INSTANCE_FLAG, "piet@example.com")

    assert "does not deliver" in result.stderr
    assert "Sent a password reset link" not in result.stdout
    assert "Not delivered" in result.stdout
    assert "piet@example.com" in result.stdout
    assert "1 passed to the e-mail backend but not delivered" in result.stdout
    # The operator asked for exactly this, so it is not an error.
    assert result.error is None


@pytest.mark.django_db
def test_test_instance_flag_still_reports_addresses_it_skipped(site_config, settings):
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    _member("piet", "piet@example.com")
    _member("gone", "gone@example.com", is_active=False)

    result = _run(TEST_INSTANCE_FLAG, "piet@example.com", "gone@example.com")

    assert len(mail.outbox) == 1
    assert "1 passed to the e-mail backend but not delivered" in result.stdout
    assert result.error is not None
    assert "gone@example.com (the account is inactive)" in result.error
    assert "piet@example.com" not in result.error


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
def test_test_instance_flag_is_refused_on_a_backend_that_delivers(site_config, dry_run):
    """The flag is for test instances; it must not become a habit elsewhere."""
    _member("piet", "piet@example.com")
    extra = ["--dry-run"] if dry_run else []

    result = _run(TEST_INSTANCE_FLAG, *extra, "piet@example.com")

    assert mail.outbox == []
    assert result.error is not None
    assert TEST_INSTANCE_FLAG in result.error
    assert "delivers mail" in result.error


@pytest.mark.django_db
def test_dry_run_on_a_non_delivering_backend_only_warns(site_config, settings):
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    _member("piet", "piet@example.com")

    result = _run("--dry-run", "piet@example.com")

    assert result.error is None
    assert mail.outbox == []
    assert "does not deliver" in result.stderr
    assert "Would send a password reset link to piet@example.com" in result.stdout
    assert "Not delivered" not in result.stdout


# --- links that only work on this machine ----------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8001", "http://localhost:8001", "http://127.0.0.2"]
)
@pytest.mark.parametrize("extra", [[], ["--allow-dev-mode"]])
def test_refuses_to_mail_links_that_only_work_on_this_machine(
    site_config, settings, url, extra
):
    """``--allow-dev-mode`` is about dev mode only; it does not lift this."""
    _use_local_site_address(site_config, settings, url)
    _member("piet", "piet@example.com")

    result = _run(*extra, "piet@example.com")

    assert mail.outbox == []
    assert result.error is not None
    assert url in result.error
    assert "only work on this machine" in result.error


@pytest.mark.django_db
def test_local_links_are_allowed_when_nothing_is_delivered(site_config, settings):
    """A developer trying the command locally: console or in-memory backend."""
    _use_local_site_address(site_config, settings)
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    _member("piet", "piet@example.com")

    result = _run(TEST_INSTANCE_FLAG, "piet@example.com")

    assert len(mail.outbox) == 1
    assert "only work on this machine" in result.stderr
    assert result.error is None


# --- links that are not https ----------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [[], ["--allow-dev-mode"]])
def test_refuses_to_mail_links_that_are_not_https(site_config, extra):
    site_config.canonical_url = "http://club.example.org"
    site_config.save()
    _member("piet", "piet@example.com")

    result = _run(*extra, "piet@example.com")

    assert mail.outbox == []
    assert result.error is not None
    assert result.error.startswith("Nothing was sent")
    # Read from the configuration, not written out again: a bare URL literal
    # on the left of "in" is reported by code scanning as a URL check.
    assert site_config.canonical_url in result.error
    assert "not https" in result.error


@pytest.mark.django_db
def test_dry_run_warns_about_links_that_are_not_https(site_config):
    site_config.canonical_url = "http://club.example.org"
    site_config.save()
    _member("piet", "piet@example.com")

    result = _run("--dry-run", "piet@example.com")

    assert result.error is None
    assert "not https" in result.stderr
    assert "Would send a password reset link to piet@example.com" in result.stdout


@pytest.mark.django_db
def test_http_links_are_allowed_on_a_test_instance(site_config, settings):
    site_config.canonical_url = "http://staging.example.org:8001"
    site_config.save()
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    _member("piet", "piet@example.com")

    result = _run(TEST_INSTANCE_FLAG, "piet@example.com")

    assert result.error is None
    assert "not https" in result.stderr
    assert "http://staging.example.org:8001/reset/" in mail.outbox[0].body


@pytest.mark.django_db
def test_dry_run_warns_about_local_links_instead_of_refusing(site_config, settings):
    _use_local_site_address(site_config, settings)
    _member("piet", "piet@example.com")

    result = _run("--dry-run", "piet@example.com")

    assert result.error is None
    assert "only work on this machine" in result.stderr
    assert "Would send a password reset link to piet@example.com" in result.stdout


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "site_url", ["", "/", "club.example.org", "ftp://club.example.org"]
)
def test_refuses_a_site_address_that_cannot_carry_a_link(
    site_config, monkeypatch, site_url, dry_run
):
    monkeypatch.setattr(f"{COMMAND_MODULE}.get_canonical_url", lambda: site_url)
    _member("piet", "piet@example.com")

    result = _run(*(["--dry-run"] if dry_run else []), "piet@example.com")

    assert mail.outbox == []
    assert result.error is not None
    assert "is not an http:// or https:// URL with a host" in result.error


# --- EMAIL_DEV_MODE --------------------------------------------------------


@pytest.mark.django_db
def test_refuses_to_send_in_dev_mode_without_the_flag(site_config, settings):
    settings.EMAIL_DEV_MODE = True
    settings.EMAIL_DEV_MODE_REDIRECT_TO = "dev@example.com"
    _member("piet", "piet@example.com")

    result = _run("piet@example.com")

    assert mail.outbox == []
    assert result.error is not None
    assert "EMAIL_DEV_MODE" in result.error
    assert "--allow-dev-mode" in result.error


@pytest.mark.django_db
def test_allow_dev_mode_sends_to_the_real_address(site_config, settings):
    settings.EMAIL_DEV_MODE = True
    settings.EMAIL_DEV_MODE_REDIRECT_TO = "dev@example.com"
    _member("piet", "piet@example.com")

    result = _run("--allow-dev-mode", "piet@example.com")

    assert result.error is None
    assert [m.to for m in mail.outbox] == [["piet@example.com"]]
    assert "EMAIL_DEV_MODE" in result.stderr


@pytest.mark.django_db
def test_dry_run_in_dev_mode_warns_instead_of_refusing(site_config, settings):
    settings.EMAIL_DEV_MODE = True
    _member("piet", "piet@example.com")

    result = _run("--dry-run", "piet@example.com")

    assert result.error is None
    assert "EMAIL_DEV_MODE" in result.stderr


@pytest.mark.django_db
def test_dev_mode_is_only_a_warning_when_nothing_is_delivered(site_config, settings):
    settings.EMAIL_DEV_MODE = True
    settings.EMAIL_BACKEND = LOCMEM_BACKEND
    _member("piet", "piet@example.com")

    result = _run(TEST_INSTANCE_FLAG, "piet@example.com")

    assert len(mail.outbox) == 1
    assert "EMAIL_DEV_MODE" in result.stderr
    assert result.error is None


# ---------------------------------------------------------------------------
# Errors that are not about one recipient
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_unexpected_error_stops_the_batch_and_says_what_was_left(
    site_config, monkeypatch, error
):
    _member("one", "one@example.com")
    _member("two", "two@example.com")
    _member("three", "three@example.com")
    calls = []

    def broken_send(self, *args, **kwargs):
        calls.append(self.to[0])
        if len(calls) == 2:
            raise error("template bug")
        mail.outbox.append(self)
        return 1

    monkeypatch.setattr("members.forms.EmailMultiAlternatives.send", broken_send)
    result = _Result()

    with pytest.raises(error, match="template bug"):
        call_command(
            "send_password_reset",
            "ghost@example.com",
            "one@example.com",
            "two@example.com",
            "three@example.com",
            stdout=result.out,
            stderr=result.err,
        )

    assert calls == ["one@example.com", "two@example.com"]
    assert "Stopped early" in result.stderr
    assert "1 sent" in result.stderr
    assert (
        "Stopped while handling: two@example.com (it may or may not have been sent"
        in result.stderr
    )
    assert "Not attempted: three@example.com" in result.stderr
    assert "Not sent to ghost@example.com: no account has this address" in result.stderr


@pytest.mark.django_db
def test_refused_recipient_is_reported_but_the_address_is_kept_out_of_the_log(
    site_config, monkeypatch, caplog
):
    """smtplib puts the refused address in the exception text, so the log
    record carries the member ID and the error type only."""
    member = _member("one", "one@example.com")

    def refused(self, *args, **kwargs):
        raise smtplib.SMTPRecipientsRefused({"one@example.com": (550, b"no such user")})

    monkeypatch.setattr("members.forms.EmailMultiAlternatives.send", refused)

    with caplog.at_level("ERROR", logger=COMMAND_MODULE):
        result = _run("one@example.com")

    assert "SMTPRecipientsRefused" in result.stderr
    assert result.error is not None
    record = next(r for r in caplog.records if r.name == COMMAND_MODULE)
    assert str(member.pk) in record.getMessage()
    assert "SMTPRecipientsRefused" in record.getMessage()
    assert record.exc_info is None
    assert "one@example.com" not in caplog.text


# ---------------------------------------------------------------------------
# The command's account rules are the web form's
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_command_and_web_form_agree_on_who_gets_a_link(site_config):
    """``Command._resolve`` re-implements ``get_users`` of the web form so that
    it can give reasons; this fails if the two drift apart."""
    _member("active", "active@example.com")
    oauth = _member("oauth", "oauth@example.com")
    oauth.set_unusable_password()
    oauth.save()
    _member("gone", "gone@example.com", is_active=False)
    command = Command()
    form = DirectRecipientPasswordResetForm()

    for email in (
        "active@example.com",
        "ACTIVE@example.com",
        "oauth@example.com",
        "gone@example.com",
        "nobody@example.com",
    ):
        member, _reason = command._resolve(email)
        assert ([member] if member else []) == list(form.get_users(email)), email
