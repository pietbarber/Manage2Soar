"""
Tests for membership application withdrawal notifications.
Tests HTML/text email rendering for withdrawn applications and the
in-app notification path that must not depend on email configuration.
"""

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from members.models import Member
from members.models_applications import MembershipApplication
from members.signals import notify_membership_managers_of_withdrawal
from notifications.models import Notification
from siteconfig.models import SiteConfiguration
from utils.email_testing import email_text


class ApplicationWithdrawalEmailTests(TestCase):
    """Test HTML email rendering for membership application withdrawals."""

    def setUp(self):
        """Set up test data."""
        # Create site configuration
        self.config = SiteConfiguration.objects.create(
            club_name="Test Soaring Club",
            domain_name="testclub.com",
            club_abbreviation="TSC",
        )

        # Create member managers
        self.member_manager = Member.objects.create_user(
            username="manager@test.com",
            email="manager@test.com",
            first_name="Manager",
            last_name="Person",
        )
        self.member_manager.member_manager = True
        self.member_manager.membership_status = "Full Member"
        self.member_manager.save()

        # Clear any existing emails
        mail.outbox = []

    @override_settings(
        DEFAULT_FROM_EMAIL="noreply@testclub.com",
        SITE_URL="https://testclub.com",
        EMAIL_DEV_MODE=False,
    )
    def test_html_email_rendering(self):
        """Test that HTML email template renders correctly for withdrawals."""
        # Create a test application
        application = MembershipApplication.objects.create(
            first_name="John",
            last_name="Withdrew",
            email="john@example.com",
            phone="555-1234",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Withdrew",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-5678",
            soaring_goals="Changed my mind about soaring",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            status="withdrawn",
        )

        # Trigger the notification
        notify_membership_managers_of_withdrawal(application)

        # Check that email was sent
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]

        # Verify HTML content exists
        self.assertEqual(len(email.alternatives), 1)
        html_content = email_text(email.alternatives[0][0])
        self.assertIn("text/html", email.alternatives[0][1])

        # Verify HTML structure and content
        self.assertIn("Test Soaring Club", html_content)
        self.assertIn("Application Withdrawn", html_content)
        self.assertIn("John Withdrew", html_content)
        self.assertIn("john@example.com", html_content)

        # Verify plain text fallback also has content
        self.assertIn("John Withdrew", email.body)
        self.assertIn("john@example.com", email.body)
        self.assertIn("WITHDRAWN", email.body)  # Text template uses all caps

        # Verify subject
        self.assertIn("Withdrawn", email.subject)

        # Verify recipient
        self.assertIn("manager@test.com", email.to)

    @override_settings(
        DEFAULT_FROM_EMAIL="noreply@testclub.com",
        SITE_URL="https://testclub.com",
        EMAIL_DEV_MODE=False,
    )
    def test_html_email_with_withdrawal_reason(self):
        """Test HTML email rendering with withdrawal reason."""
        application = MembershipApplication.objects.create(
            first_name="Jane",
            last_name="Changed",
            email="jane@example.com",
            phone="555-9999",
            address_line1="456 Oak Ave",
            city="Springfield",
            state="IL",
            zip_code="62701",
            emergency_contact_name="John Changed",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-8888",
            soaring_goals="Going to a different club",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            status="withdrawn",
        )

        notify_membership_managers_of_withdrawal(application)

        email = mail.outbox[0]
        html_content = email_text(email.alternatives[0][0])

        # Verify applicant info appears
        self.assertIn("Jane Changed", html_content)
        self.assertIn("jane@example.com", html_content)

        # Verify plain text version
        self.assertIn("Jane", email.body)

    @override_settings(DEFAULT_FROM_EMAIL="noreply@testclub.com", EMAIL_DEV_MODE=False)
    def test_no_email_when_no_managers(self):
        """Test that no email is sent when no member managers exist."""
        # Remove member manager privilege
        Member.objects.filter(member_manager=True).update(member_manager=False)
        Member.objects.filter(webmaster=True).update(webmaster=False)

        application = MembershipApplication.objects.create(
            first_name="No",
            last_name="Manager",
            email="nomanager@example.com",
            phone="555-2222",
            address_line1="123 Test St",
            city="Nowhere",
            state="XX",
            zip_code="00000",
            emergency_contact_name="Contact",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-3333",
            soaring_goals="Learn to fly",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            status="withdrawn",
        )

        notify_membership_managers_of_withdrawal(application)

        # Check that no email was sent
        self.assertEqual(len(mail.outbox), 0)


class ApplicationWithdrawalNotificationTests(TestCase):
    """Regression tests for the in-app withdrawal notification path.

    The in-app notification must be created even when ``DEFAULT_FROM_EMAIL``
    is unconfigured (an earlier version referenced sanitization locals that
    only existed inside the email branch, and the resulting NameError was
    swallowed), the create call must match the Notification model's schema
    (an earlier version passed nonexistent fields, raising a swallowed
    TypeError), and user-supplied applicant values must be stripped of CR/LF
    before being interpolated into the message. Because the dedupe helper
    keys on (user, message), the message must carry the application ID so
    distinct applications from the same applicant are not deduped into one
    notification.
    """

    def setUp(self):
        """Set up a site configuration and one member manager."""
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
        mail.outbox = []

    def _withdrawn_application(self, first_name, last_name, email):
        """Create a withdrawn application with the given applicant values."""
        return MembershipApplication.objects.create(
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone="555-1234",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-5678",
            soaring_goals="Learn to fly",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            status="withdrawn",
        )

    @override_settings(
        DEFAULT_FROM_EMAIL="",
        SITE_URL="https://testclub.com",
        EMAIL_DEV_MODE=False,
    )
    def test_in_app_notification_created_without_email_configuration(self):
        """An unconfigured DEFAULT_FROM_EMAIL must not block in-app notices."""
        application = self._withdrawn_application(
            "John", "Withdrew", "john@example.com"
        )

        notify_membership_managers_of_withdrawal(application)

        self.assertEqual(len(mail.outbox), 0)
        notification = Notification.objects.get(user=self.member_manager)
        self.assertIn("John Withdrew", notification.message)
        self.assertIn("john@example.com", notification.message)
        self.assertEqual(
            notification.url,
            reverse(
                "members:membership_application_detail",
                args=[application.application_id],
            ),
        )

    @override_settings(
        DEFAULT_FROM_EMAIL="noreply@testclub.com",
        SITE_URL="https://testclub.com",
        EMAIL_DEV_MODE=False,
    )
    def test_notification_message_strips_applicant_newlines(self):
        """CR/LF in applicant values must not survive into the message."""
        application = self._withdrawn_application(
            "Bad\rName", "Injected\nLine", "bad\r\n@example.com"
        )

        notify_membership_managers_of_withdrawal(application)

        notification = Notification.objects.get(user=self.member_manager)
        self.assertNotIn("\r", notification.message)
        self.assertNotIn("\n", notification.message)
        # CR is removed, LF becomes a space (see notify_membership_managers...).
        self.assertIn("BadName", notification.message)
        self.assertIn("Injected Line", notification.message)

    @override_settings(
        DEFAULT_FROM_EMAIL="",
        SITE_URL="https://testclub.com",
        EMAIL_DEV_MODE=False,
    )
    def test_distinct_applications_from_same_applicant_not_deduped(self):
        """Two withdrawals by one applicant must each get their own notice.

        The dedupe helper keys on (user, message) and ignores the URL, so
        the application ID in the message is what keeps the second
        notification from being suppressed behind the first's link.
        """
        first = self._withdrawn_application("Repeat", "Applicant", "repeat@example.com")
        second = self._withdrawn_application(
            "Repeat", "Applicant", "repeat@example.com"
        )

        notify_membership_managers_of_withdrawal(first)
        notify_membership_managers_of_withdrawal(second)

        notifications = Notification.objects.filter(user=self.member_manager).order_by(
            "id"
        )
        self.assertEqual(notifications.count(), 2)

        expected_urls = [
            reverse(
                "members:membership_application_detail",
                args=[app.application_id],
            )
            for app in (first, second)
        ]
        for notification, expected_url in zip(notifications, expected_urls):
            self.assertIn(expected_url, notification.url)
