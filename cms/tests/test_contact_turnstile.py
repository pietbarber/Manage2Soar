"""Integration tests for optional Cloudflare Turnstile on the contact form.

Issue #1099. All Cloudflare traffic is mocked at ``utils.turnstile.requests.post``
-- no test here (or anywhere in the suite) reaches live Cloudflare. The mocked
responses mirror Cloudflare's documented siteverify payloads.

Coverage per the approved plan:
- disabled mode = today's exact behavior, zero HTTP calls
- ready mode: happy path, per-code rejections with input preserved, hostname
  checks (including explicit www. aliases), credential-error alerting with
  DB-backed cooldown dedup, honeypot/keyword checks running before Cloudflare
- misconfigured mode: blocked submissions, never a silent bypass
- hostname validation through the model/admin-form path
- the SiteConfiguration admin changeform warning
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from cryptography.fernet import Fernet
from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from cms.models import VisitorContact
from cms.views import (
    _TURNSTILE_RETRY_MESSAGES,
    _TURNSTILE_SERVICE_FAILURE_OUTCOMES,
    _TURNSTILE_UNAVAILABLE_MESSAGE,
    TURNSTILE_ALERT_MARKER,
    TURNSTILE_SERVICE_ALERT_MARKER,
)
from members.models import Member
from notifications.models import Notification
from siteconfig.admin import SiteConfigurationAdminForm
from siteconfig.models import SiteConfiguration
from siteconfig.turnstile_crypto import (
    TurnstileCredentialError,
    encrypt_turnstile_secret,
)
from utils.turnstile import TURNSTILE_OUTCOMES, get_permitted_hostnames

TEST_TURNSTILE_SECRET = "deployment-secret"
TEST_TURNSTILE_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")

CONTACT_SETTINGS_OVERRIDES = {
    "DEFAULT_FROM_EMAIL": "noreply@testclub.com",
    "SITE_URL": "https://testclub.com",
    "EMAIL_DEV_MODE": False,
    "TURNSTILE_SECRET_ENCRYPTION_KEY": TEST_TURNSTILE_ENCRYPTION_KEY,
}

VALID_POST = {
    "name": "Real Visitor",
    "email": "visitor@example.com",
    "phone": "555-0100",
    "subject": "Membership inquiry",
    "message": "I would like to know more about joining the club.",
    "website": "",  # honeypot left empty
}


def siteverify_ok(hostname="testclub.com"):
    """A mocked siteverify success response."""
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "success": True,
        "challenge_ts": "2026-01-01T00:00:00Z",
        "hostname": hostname,
    }
    return response


def siteverify_failure(*codes, status_code=200):
    """A mocked siteverify failure response with the given error codes.

    Real Cloudflare delivers credential errors (``*-input-secret``) with
    HTTP 400; pass ``status_code=400`` to mirror that exactly.
    """
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = {
        "success": False,
        "error-codes": list(codes),
    }
    return response


def siteverify_bad_hostname(hostname="not a hostname"):
    """A mocked siteverify success whose hostname fails validation.

    Mirrors a Cloudflare response carrying a hostname the server-side
    ``is_valid_hostname`` check rejects (e.g. a value with spaces that no
    real Cloudflare payload would ever contain).
    """
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {
        "success": True,
        "challenge_ts": "2026-01-01T00:00:00Z",
        "hostname": hostname,
    }
    return response


def test_retry_messages_only_use_known_outcomes():
    """Every key of the visitor-facing retry map must be a real outcome.

    The subset assertion catches stale or invented keys in
    ``_TURNSTILE_RETRY_MESSAGES`` only -- it does NOT fail when a new outcome
    is added to utils.turnstile. Outcomes without a retry message are
    intentional: the view falls back to ``_TURNSTILE_UNAVAILABLE_MESSAGE``.
    """
    assert set(_TURNSTILE_RETRY_MESSAGES) <= TURNSTILE_OUTCOMES


def test_service_failure_outcomes_are_known_outcomes():
    """The service-failure frozenset must only name real outcomes.

    The view alerts under the service marker for exactly these outcomes;
    an invented name here would silently never alert.
    """
    assert _TURNSTILE_SERVICE_FAILURE_OUTCOMES <= TURNSTILE_OUTCOMES


class ContactTurnstileTestMixin:
    """Shared fixtures: one tenant config, a member manager, a webmaster."""

    def setUp(self):
        self.config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            domain_name="testclub.com",
            club_abbreviation="TSC",
        )

        self.member_manager = Member.objects.create_user(
            username="manager@test.com",
            email="manager@test.com",
            first_name="Manager",
            last_name="Person",
        )
        self.member_manager.member_manager = True
        self.member_manager.membership_status = "Full Member"
        self.member_manager.save()

        self.webmaster = Member.objects.create_user(
            username="webmaster@test.com",
            email="webmaster@test.com",
            first_name="Web",
            last_name="Master",
        )
        self.webmaster.webmaster = True
        self.webmaster.membership_status = "Full Member"
        self.webmaster.save()

        mail.outbox = []

    def enable_turnstile(self, site_key="sitekey-test", allowed=""):
        """Turn on the tenant's Turnstile flag with a public site key."""
        self.config.turnstile_contact_enabled = True
        self.config.turnstile_site_key = site_key
        self.config.turnstile_allowed_hostnames = allowed
        self.config.save()

    def set_turnstile_secret(self, secret=TEST_TURNSTILE_SECRET):
        """Store a test credential only as encrypted model field material."""
        self.config.turnstile_secret_encrypted = (
            encrypt_turnstile_secret(secret) if secret else ""
        )
        self.config.save()

    def post_contact(self, token="good-token", **overrides):
        data = dict(VALID_POST)
        data["cf-turnstile-response"] = token
        data.update(overrides)
        return self.client.post(reverse("contact"), data)

    def marker_alerts(self):
        return Notification.objects.filter(message__startswith=TURNSTILE_ALERT_MARKER)

    def service_marker_alerts(self):
        return Notification.objects.filter(
            message__startswith=TURNSTILE_SERVICE_ALERT_MARKER
        )

    def assertBlockedWithMessage(
        self, response, message, *, expected_contacts=0, expected_mails=0
    ):
        """A rejected submission: no NEW row/mail, bound form with message.

        ``expected_contacts``/``expected_mails`` let tests that already made
        a successful submission assert the rejected POST added nothing rather
        than that the database is empty.
        """
        self.assertEqual(response.status_code, 200)
        self.assertEqual(VisitorContact.objects.count(), expected_contacts)
        self.assertEqual(len(mail.outbox), expected_mails)
        form = response.context["form"]
        self.assertIn(message, form.non_field_errors())


@override_settings(**CONTACT_SETTINGS_OVERRIDES)
class ContactTurnstileDisabledTests(ContactTurnstileTestMixin, TestCase):
    """Turnstile disabled: today's exact behavior, zero Cloudflare calls."""

    def test_get_renders_no_turnstile_anywhere(self):
        response = self.client.get(reverse("contact"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["turnstile_mode"], "off")
        self.assertNotIn("turnstile_site_key", response.context)
        self.assertNotIn("challenges.cloudflare.com", response.content.decode())

    @patch("utils.turnstile.requests.post")
    def test_post_submits_without_any_cloudflare_call(self, post_mock):
        response = self.post_contact()
        self.assertRedirects(response, reverse("contact_success"))
        self.assertEqual(VisitorContact.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        post_mock.assert_not_called()

        # The member manager was notified about the new contact, and no
        # Turnstile configuration alert exists.
        self.assertTrue(
            Notification.objects.filter(
                user=self.member_manager,
                message__contains="New visitor contact from",
            ).exists()
        )
        self.assertEqual(self.marker_alerts().count(), 0)

    def test_disabled_and_public_queries_do_not_select_credential(self):
        requests = (
            lambda: self.client.get(reverse("contact")),
            lambda: self.client.get(reverse("contact_success")),
            lambda: self.post_contact(),
        )
        for make_request in requests:
            with self.subTest(request=make_request):
                with CaptureQueriesContext(connection) as queries:
                    response = make_request()
                self.assertIn(response.status_code, (200, 302))
                credential_queries = [
                    query["sql"]
                    for query in queries.captured_queries
                    if "turnstile_secret_encrypted" in query["sql"]
                ]
                self.assertEqual(credential_queries, [])


@override_settings(**CONTACT_SETTINGS_OVERRIDES)
class ContactTurnstileReadyTests(ContactTurnstileTestMixin, TestCase):
    """Turnstile enabled with both keys present."""

    def setUp(self):
        super().setUp()
        self.enable_turnstile()
        self.set_turnstile_secret()
        self.assertNotEqual(
            self.config.turnstile_secret_encrypted, TEST_TURNSTILE_SECRET
        )

    def test_get_renders_widget_and_never_the_secret(self):
        response = self.client.get(reverse("contact"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["turnstile_mode"], "ready")
        self.assertEqual(response.context["turnstile_site_key"], "sitekey-test")
        content = response.content.decode()
        self.assertIn('data-sitekey="sitekey-test"', content)
        self.assertIn("challenges.cloudflare.com/turnstile/v0/api.js", content)
        self.assertNotIn(TEST_TURNSTILE_SECRET, content)
        self.assertNotIn(self.config.turnstile_secret_encrypted, content)
        # The context carries a public-fields-only projection, so no template
        # change can accidentally reach the ciphertext through site_config.
        projection = response.context["site_config"]
        self.assertFalse(hasattr(projection, "turnstile_secret_encrypted"))
        self.assertFalse(hasattr(projection, "turnstile_site_key_configured"))

    @patch("utils.turnstile.requests.post")
    def test_happy_path_saves_and_notifies(self, post_mock):
        post_mock.return_value = siteverify_ok("testclub.com")

        response = self.post_contact(token="good-token")

        self.assertRedirects(response, reverse("contact_success"))
        self.assertEqual(VisitorContact.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(
            Notification.objects.filter(
                user=self.member_manager,
                message__contains="New visitor contact from",
            ).exists()
        )
        # An ordinary success creates no configuration alerts.
        self.assertEqual(self.marker_alerts().count(), 0)

        # The decrypted secret is passed transiently, the token comes from
        # the POST, and the request used the configured bounded timeout.
        _, kwargs = post_mock.call_args
        self.assertEqual(kwargs["data"]["response"], "good-token")
        self.assertEqual(kwargs["data"]["secret"], TEST_TURNSTILE_SECRET)
        self.assertEqual(kwargs["timeout"], settings.TURNSTILE_VERIFY_TIMEOUT)
        # The visitor's client IP is forwarded -- asserted against the saved
        # row so the check stays robust to _get_client_ip's internals.
        self.assertEqual(
            kwargs["data"]["remoteip"], VisitorContact.objects.get().ip_address
        )

    @patch("utils.turnstile.requests.post")
    def test_invalid_token_rejected_with_retry_message(self, post_mock):
        post_mock.return_value = siteverify_failure("invalid-input-response")

        response = self.post_contact(token="bad-token")

        self.assertBlockedWithMessage(
            response, _TURNSTILE_RETRY_MESSAGES["invalid-token"]
        )
        # The message reaches the rendered page, HTML-escaped by the template.
        self.assertIn(
            escape(_TURNSTILE_RETRY_MESSAGES["invalid-token"]),
            response.content.decode(),
        )
        # Visitor input is preserved on the re-rendered form.
        form = response.context["form"]
        self.assertEqual(form.data["subject"], VALID_POST["subject"])
        self.assertEqual(form.data["message"], VALID_POST["message"])
        # No notification of any kind for an ordinary verification failure.
        self.assertEqual(Notification.objects.count(), 0)

    @patch("utils.turnstile.requests.post")
    def test_expired_token_rejected_with_reverify_message(self, post_mock):
        post_mock.return_value = siteverify_failure("timeout-or-duplicate")

        response = self.post_contact(token="stale-token")

        self.assertBlockedWithMessage(
            response, _TURNSTILE_RETRY_MESSAGES["expired-or-duplicate"]
        )
        self.assertEqual(Notification.objects.count(), 0)

    @patch("utils.turnstile.requests.post")
    def test_hostname_mismatch_alerts_webmasters_under_configuration_marker(
        self, post_mock
    ):
        # The token verified, but the hostname it was issued for is not
        # among the permitted ones: an administrative misconfiguration
        # (e.g. a hostname added to the widget but not to SiteConfiguration)
        # that silently blocks every affected submission unless an alert
        # fires. WARNING log, alert under the configuration marker naming
        # the offending (normalized, safe) hostname -- not the service one.
        post_mock.return_value = siteverify_ok("other.example")

        with self.assertLogs("cms.views", level="WARNING") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertTrue(
            any("category=hostname-mismatch" in line for line in logs.output),
            "The reject must be logged at WARNING with its category",
        )
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual(alert.user, self.webmaster)
        self.assertIn("other.example", alert.message)
        self.assertEqual(self.service_marker_alerts().count(), 0)
        self.assertFalse(Notification.objects.filter(user=self.member_manager).exists())

    @patch("utils.turnstile.requests.post")
    def test_www_alias_requires_explicit_configuration(self, post_mock):
        # The widget passes for www.testclub.com, but the server-side
        # hostname check only knows explicitly configured hostnames.
        post_mock.return_value = siteverify_ok("www.testclub.com")
        response = self.post_contact()
        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)

        # Adding the alias explicitly allows it through.
        self.config.turnstile_allowed_hostnames = "www.testclub.com"
        self.config.save()

        post_mock.return_value = siteverify_ok("www.testclub.com")
        response = self.post_contact()
        self.assertRedirects(response, reverse("contact_success"))
        self.assertEqual(VisitorContact.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    @patch("utils.turnstile.requests.post")
    def test_invalid_input_secret_blocks_logs_error_and_alerts(self, post_mock):
        # HTTP 400 mirrors what real Cloudflare returns for credential
        # errors -- the alerting path must fire on that status too.
        post_mock.return_value = siteverify_failure(
            "invalid-input-secret", status_code=400
        )

        with self.assertLogs("cms.views", level="ERROR") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertTrue(
            any("configuration-error" in line for line in logs.output),
            "The reject must be logged at ERROR with its category",
        )

        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual(alert.user, self.webmaster)
        self.assertIn("invalid-input-secret", alert.message)
        # Only the webmaster is alerted; the member manager hears nothing.
        self.assertFalse(Notification.objects.filter(user=self.member_manager).exists())

    @patch("utils.turnstile.requests.post")
    def test_unknown_cloudflare_error_strings_do_not_reach_alerts_or_logs(
        self, post_mock
    ):
        unknown = "untrusted-cloudflare-response-string"
        post_mock.return_value = siteverify_failure(
            "invalid-input-secret", unknown, status_code=400
        )

        with self.assertLogs(level="ERROR") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        alert_message = alerts.get().message
        self.assertIn("invalid-input-secret", alert_message)
        self.assertNotIn(unknown, alert_message)
        self.assertNotIn(unknown, "\n".join(logs.output))

    @patch("utils.turnstile.requests.post")
    def test_missing_secret_blocks_submission_without_silent_bypass(self, post_mock):
        self.set_turnstile_secret("")

        with self.assertLogs("cms.views", level="ERROR"):
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        # A missing secret short-circuits: no HTTP call is made at all.
        post_mock.assert_not_called()
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        # The alert names the model-backed credential, not a settings value.
        self.assertIn(
            "secret key is missing from SiteConfiguration", alerts.get().message
        )

    def test_get_misconfigured_renders_notice_and_alerts(self):
        self.config.turnstile_site_key = ""
        self.config.save()

        with self.assertLogs("cms.views", level="ERROR"):
            response = self.client.get(reverse("contact"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["turnstile_mode"], "misconfigured")
        content = response.content.decode()
        self.assertIn("temporarily unavailable", content)
        # The widget script is never rendered in the misconfigured state.
        self.assertNotIn("challenges.cloudflare.com", content)
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        self.assertIn("site key", alerts.get().message)

    @patch("utils.turnstile.requests.post")
    def test_missing_site_key_blocks_submission(self, post_mock):
        self.config.turnstile_site_key = ""
        self.config.save()

        with self.assertLogs("cms.views", level="ERROR"):
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        post_mock.assert_not_called()
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        self.assertIn("site key", alerts.get().message)

    @patch("cms.views.get_turnstile_secret")
    def test_missing_site_key_precedes_credential_decryption(self, get_secret_mock):
        self.config.turnstile_site_key = ""
        self.config.turnstile_secret_encrypted = "undecryptable-ciphertext"
        self.config.save()
        get_secret_mock.side_effect = TurnstileCredentialError(
            "The stored Turnstile secret could not be decrypted."
        )

        with self.assertLogs("cms.views", level="ERROR"):
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        get_secret_mock.assert_not_called()
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        self.assertIn("site key", alerts.get().message)
        self.assertNotIn("decrypt", alerts.get().message)

    @patch("cms.views.get_turnstile_secret")
    @patch("utils.turnstile.requests.post")
    def test_secret_decryption_failure_blocks_logs_error_and_alerts(
        self, post_mock, get_secret_mock
    ):
        # Site key present but the stored ciphertext cannot be decrypted
        # (e.g. the deployment encryption key was lost or rotated): the
        # submission is blocked, no Cloudflare call is made, and the alert
        # describes the problem without echoing the exception material --
        # cryptographic errors can contain key or ciphertext fragments.
        get_secret_mock.side_effect = TurnstileCredentialError(
            "undecryptable-material-must-not-leak"
        )

        with self.assertLogs("cms.views", level="ERROR") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        post_mock.assert_not_called()
        self.assertTrue(
            any("configuration-error" in line for line in logs.output),
            "The reject must be logged at ERROR with its category",
        )
        alerts = self.marker_alerts()
        self.assertEqual(alerts.count(), 1)
        self.assertIn("could not be decrypted", alerts.get().message)
        self.assertNotIn("undecryptable-material-must-not-leak", alerts.get().message)
        self.assertNotIn("undecryptable-material-must-not-leak", "\n".join(logs.output))
        # Only the webmaster is alerted.
        self.assertFalse(Notification.objects.filter(user=self.member_manager).exists())

    @patch("utils.turnstile.requests.post")
    def test_alerts_dedup_within_cooldown(self, post_mock):
        post_mock.return_value = siteverify_failure("invalid-input-secret")

        self.post_contact()
        self.post_contact()
        self.post_contact()

        self.assertEqual(self.marker_alerts().count(), 1)

    @patch("utils.turnstile.requests.post")
    def test_read_or_dismissed_alert_still_dedupes(self, post_mock):
        post_mock.return_value = siteverify_failure("invalid-input-secret")

        self.post_contact()
        # A webmaster who has read and dismissed the alert does not re-arm
        # the cooldown window.
        Notification.objects.update(read=True, dismissed=True)
        self.post_contact()

        self.assertEqual(self.marker_alerts().count(), 1)

    @patch("utils.turnstile.requests.post")
    def test_alert_rearms_after_cooldown_expires(self, post_mock):
        post_mock.return_value = siteverify_failure("invalid-input-secret")

        self.post_contact()
        Notification.objects.update(created_at=timezone.now() - timedelta(hours=2))
        self.post_contact()

        self.assertEqual(self.marker_alerts().count(), 2)

    @patch("utils.turnstile.requests.post")
    def test_service_failure_alerts_webmasters_under_service_marker(self, post_mock):
        # A Cloudflare 5xx (an outage) maps to service-error: submissions
        # are blocked, the reject is logged at WARNING (a transient outage
        # is not a misconfiguration), and webmasters get an alert under the
        # service marker instead of the configuration marker.
        post_mock.return_value = siteverify_failure("internal-error", status_code=500)

        with self.assertLogs("cms.views", level="WARNING") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertTrue(
            any("category=service-error" in line for line in logs.output),
            "The reject must be logged at WARNING with its category",
        )
        alerts = self.service_marker_alerts()
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual(alert.user, self.webmaster)
        self.assertIn("service-error", alert.message)
        # The two alert types stay separate: no configuration alert.
        self.assertEqual(self.marker_alerts().count(), 0)
        self.assertFalse(Notification.objects.filter(user=self.member_manager).exists())

    @patch("utils.turnstile.requests.post")
    def test_timeout_alerts_webmasters_under_service_marker(self, post_mock):
        # A network timeout (no HTTP response at all) also maps to a service
        # failure: WARNING log with the outcome as its category, alert under
        # the service marker, submissions still blocked.
        post_mock.side_effect = requests.exceptions.ConnectTimeout()

        with self.assertLogs("cms.views", level="WARNING") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertTrue(
            any("category=timeout" in line for line in logs.output),
            "The reject must be logged at WARNING with its category",
        )
        alerts = self.service_marker_alerts()
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual(alert.user, self.webmaster)
        self.assertIn("timeout", alert.message)
        self.assertEqual(self.marker_alerts().count(), 0)

    @patch("utils.turnstile.requests.post")
    def test_invalid_response_alerts_webmasters_under_service_marker(self, post_mock):
        # A success payload whose hostname cannot even be validated is an
        # invalid-response: an unusable Cloudflare reply (service-side
        # anomaly), so it alerts under the service marker like other service
        # failures -- and the malformed value never reaches logs or alerts.
        post_mock.return_value = siteverify_bad_hostname()

        with self.assertLogs("cms.views", level="WARNING") as logs:
            response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertTrue(
            any("category=invalid-response" in line for line in logs.output),
            "The reject must be logged at WARNING with its category",
        )
        alerts = self.service_marker_alerts()
        self.assertEqual(alerts.count(), 1)
        self.assertEqual(alerts.get().user, self.webmaster)
        self.assertEqual(self.marker_alerts().count(), 0)
        for line in logs.output:
            self.assertNotIn("not a hostname", line)

    @patch("utils.turnstile.requests.post")
    def test_service_alerts_dedup_within_cooldown(self, post_mock):
        post_mock.return_value = siteverify_failure("internal-error", status_code=500)

        self.post_contact()
        self.post_contact()
        self.post_contact()

        self.assertEqual(self.service_marker_alerts().count(), 1)

    @patch("utils.turnstile.requests.post")
    def test_service_and_configuration_alerts_dedup_independently(self, post_mock):
        # Each marker has its own cooldown window: a configuration alert
        # already inside its window must not suppress the service alert,
        # and vice versa.
        Notification.objects.create(
            user=self.webmaster,
            message=f"{TURNSTILE_ALERT_MARKER} earlier configuration failure",
        )
        post_mock.return_value = siteverify_failure("internal-error", status_code=500)
        self.post_contact()
        self.assertEqual(self.service_marker_alerts().count(), 1)

        Notification.objects.create(
            user=self.webmaster,
            message=f"{TURNSTILE_SERVICE_ALERT_MARKER} earlier service failure",
        )
        post_mock.return_value = siteverify_failure("invalid-input-secret")
        self.post_contact()
        self.assertEqual(self.marker_alerts().count(), 1)

    @patch("utils.turnstile.requests.post")
    def test_alert_failure_does_not_break_retry_page(self, post_mock):
        post_mock.return_value = siteverify_failure("invalid-input-secret")

        # A broken notification path must not turn the visitor's retry page
        # into a 500: the helper swallows and logs the failure.
        with patch("notifications.models.Notification") as notification_mock:
            notification_mock.objects.filter.return_value.exists.return_value = False
            notification_mock.objects.create.side_effect = OSError("db down")
            with self.assertLogs("cms.views", level="ERROR"):
                response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        self.assertEqual(response.status_code, 200)

    @patch("utils.turnstile.requests.post")
    def test_honeypot_rejection_happens_before_cloudflare(self, post_mock):
        response = self.post_contact(website="http://spam-website.com")

        self.assertRedirects(response, reverse("contact_success"))
        self.assertEqual(VisitorContact.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        post_mock.assert_not_called()

    @patch("utils.turnstile.requests.post")
    def test_keyword_spam_rejection_happens_before_cloudflare(self, post_mock):
        self.config.contact_spam_keywords = "exclusive offer\nbook now"
        self.config.save()

        response = self.post_contact(subject="Exclusive Offer For You")

        self.assertRedirects(response, reverse("contact_success"))
        self.assertEqual(VisitorContact.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        post_mock.assert_not_called()

    @patch("utils.turnstile.requests.post")
    def test_toggle_on_and_off_round_trip(self, post_mock):
        # Off: no token needed, no call.
        self.config.turnstile_contact_enabled = False
        self.config.save()
        response = self.post_contact()
        self.assertRedirects(response, reverse("contact_success"))
        post_mock.assert_not_called()

        # On: an unverified token is rejected.
        post_mock.call_count = 0
        self.enable_turnstile()
        post_mock.return_value = siteverify_failure("invalid-input-response")
        response = self.post_contact()
        # The off-phase submission above already saved one row + one mail;
        # the rejected POST must not add to either.
        self.assertBlockedWithMessage(
            response,
            _TURNSTILE_RETRY_MESSAGES["invalid-token"],
            expected_contacts=1,
            expected_mails=1,
        )

        # Off again: submissions flow with zero Cloudflare calls.
        self.config.turnstile_contact_enabled = False
        self.config.save()
        post_mock.call_count = 0
        response = self.post_contact()
        self.assertRedirects(response, reverse("contact_success"))
        post_mock.assert_not_called()
        self.assertEqual(VisitorContact.objects.count(), 2)

    @patch("utils.turnstile.requests.post")
    def test_post_without_token_field_is_rejected(self, post_mock):
        # A POST that omits the response field entirely still goes through
        # verification: the view forwards an empty token and Cloudflare
        # rejects it with missing-input-response.
        post_mock.return_value = siteverify_failure("missing-input-response")
        data = dict(VALID_POST)

        response = self.client.post(reverse("contact"), data)

        self.assertBlockedWithMessage(
            response, _TURNSTILE_RETRY_MESSAGES["invalid-token"]
        )
        self.assertEqual(post_mock.call_count, 1)
        _, kwargs = post_mock.call_args
        self.assertEqual(kwargs["data"]["response"], "")

    @patch("utils.turnstile.requests.post")
    def test_malformed_domain_name_fails_closed_without_500(self, post_mock):
        # Regression: domain_name is free-form text, and a URL with unclosed
        # IPv6 brackets ("https://[testclub.com") used to make urlparse raise
        # inside hostname normalization -- a reachable 500 on every blocked
        # submission. Normalization must fail closed (empty -> permitted list
        # empty -> hostname-mismatch rejection) instead of crashing.
        self.config.domain_name = "https://[testclub.com"
        self.config.save()
        post_mock.return_value = siteverify_ok("testclub.com")

        response = self.post_contact()

        self.assertBlockedWithMessage(response, _TURNSTILE_UNAVAILABLE_MESSAGE)
        # The rejection fails closed with a configuration alert (the empty
        # permitted list is itself the misconfiguration) and no crash.
        self.assertEqual(self.marker_alerts().count(), 1)

    def test_misconfigured_get_without_active_webmasters(self):
        # With zero active webmaster users the helper returns before opening
        # its transaction: the page still renders the misconfigured notice
        # and logs the ERROR, but no alert rows are created (and repeated
        # failures never serialize on the config-row lock).
        self.config.turnstile_site_key = ""
        self.config.save()
        self.webmaster.is_active = False
        self.webmaster.save()

        with self.assertLogs("cms.views", level="ERROR"):
            response = self.client.get(reverse("contact"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["turnstile_mode"], "misconfigured")
        self.assertEqual(self.marker_alerts().count(), 0)


@override_settings(**CONTACT_SETTINGS_OVERRIDES)
class TurnstileHostnameValidationTests(ContactTurnstileTestMixin, TestCase):
    """turnstile_allowed_hostnames validation through real save()/form paths."""

    def assert_line_error(self, value, line_number):
        self.config.turnstile_allowed_hostnames = value
        with self.assertRaises(ValidationError) as ctx:
            self.config.save()
        errors = ctx.exception.message_dict["turnstile_allowed_hostnames"]
        self.assertIn(f"Line {line_number}", errors[0])

    def test_save_rejects_scheme_prefixed_hostname(self):
        self.assert_line_error("https://testclub.com", 1)

    def test_save_rejects_hostname_with_space(self):
        self.assert_line_error("testclub.com\nbad host name", 2)

    def test_save_rejects_hostname_with_port(self):
        self.assert_line_error("testclub.com:443", 1)

    def test_save_rejects_empty_label(self):
        self.assert_line_error("www..testclub.com", 1)

    def test_valid_alias_list_saves_and_normalizes(self):
        self.config.turnstile_allowed_hostnames = (
            "www.testclub.com\nTESTCLUB.COM\n\nclub.testclub.com"
        )
        self.config.save()
        # domain_name comes first, then the alias lines; "TESTCLUB.COM"
        # dedupes against the lowercased domain_name.
        self.assertEqual(
            get_permitted_hostnames(self.config),
            ["testclub.com", "www.testclub.com", "club.testclub.com"],
        )

    def test_admin_form_rejects_bad_hostname_naming_the_line(self):
        form = SiteConfigurationAdminForm(
            data={"turnstile_allowed_hostnames": "https://testclub.com"},
            instance=self.config,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("turnstile_allowed_hostnames", form.errors)
        self.assertIn("Line 1", str(form.errors["turnstile_allowed_hostnames"]))

    def test_admin_form_accepts_valid_alias_list(self):
        form = SiteConfigurationAdminForm(
            data={"turnstile_allowed_hostnames": "www.testclub.com"},
            instance=self.config,
        )
        form.is_valid()
        self.assertNotIn("turnstile_allowed_hostnames", form.errors)


@override_settings(**CONTACT_SETTINGS_OVERRIDES)
class TurnstileAdminChangeformTests(ContactTurnstileTestMixin, TestCase):
    """The SiteConfiguration admin warns about half-configured Turnstile."""

    def setUp(self):
        super().setUp()
        self.admin_user = Member.objects.create_superuser(
            username="admin@test.com", password="pass"
        )
        self.client.force_login(self.admin_user)
        self.change_url = reverse(
            "admin:siteconfig_siteconfiguration_change", args=[self.config.pk]
        )

    def get_changeform(self):
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_enabled_with_both_keys_missing_warns(self):
        self.enable_turnstile(site_key="")
        self.set_turnstile_secret("")
        content = self.get_changeform()
        self.assertIn("Contact form Turnstile is enabled but missing:", content)
        self.assertIn("site key and secret key", content)
        self.assertIn("Contact form submissions are being blocked", content)
        self.assertIn("Not configured", content)

    def test_enabled_with_missing_secret_warns_about_secret_only(self):
        self.enable_turnstile(site_key="sitekey-test")
        self.set_turnstile_secret("")
        content = self.get_changeform()
        self.assertIn(
            "Contact form Turnstile is enabled but missing: secret key", content
        )
        self.assertNotIn("site key and secret key", content)
        # The read-only indicators show presence for both keys.
        self.assertIn("Configured", content)
        self.assertIn("Not configured", content)

    def test_enabled_with_both_keys_present_no_warning(self):
        self.enable_turnstile(site_key="sitekey-test")
        self.set_turnstile_secret()
        content = self.get_changeform()
        self.assertNotIn("Contact form Turnstile is enabled but missing:", content)
        self.assertNotIn(TEST_TURNSTILE_SECRET, content)
        self.assertNotIn(self.config.turnstile_secret_encrypted, content)

    def test_unauthorized_staff_gets_403_without_staged_warning(self):
        # Regression: the half-configured warning must not be staged for a
        # caller who lacks the siteconfig permissions. get_object() does not
        # filter by permission and MessageMiddleware persists messages even
        # on the 403 response, so without the permission gate the tenant's
        # configuration state leaked to unauthorized staff via their next
        # page.
        self.enable_turnstile(site_key="")
        self.set_turnstile_secret("")
        unauthorized = Member.objects.create_user(
            username="nostaffperm@test.com", password="pass", is_staff=True
        )
        # Member.save() syncs is_active with membership status on every
        # save, which would make this user inactive and therefore anonymous
        # to the session backends. Desync via queryset update (which bypasses
        # save()) so the request is authenticated but unauthorized.
        Member.objects.filter(pk=unauthorized.pk).update(is_active=True)
        unauthorized.refresh_from_db()
        self.client.force_login(unauthorized)
        response = self.client.get(self.change_url)
        self.assertEqual(response.status_code, 403)
        follow_up = self.client.get(reverse("admin:index"))
        self.assertEqual(follow_up.status_code, 200)
        self.assertNotIn(
            "Contact form Turnstile is enabled but missing",
            follow_up.content.decode(),
        )
