"""
Tests for the membership application system.
"""

import io
import itertools
import re
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from members.forms_applications import MembershipApplicationForm
from members.models import EmergencyContact, Member
from members.models_applications import (
    COUNTRY_CODE_TO_MEMBER,
    MembershipApplication,
    SSAMemberConflict,
    find_member_by_ssa_number,
    resolve_new_member_status,
)
from members.views_applications import _application_withdrawal_token
from siteconfig.models import SiteConfiguration


@pytest.mark.django_db
class MembershipApplicationModelTests:
    """Test the MembershipApplication model functionality."""

    def test_create_application(self):
        """Test creating a basic membership application."""
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john.doe@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn to fly gliders",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        assert app.application_id is not None
        assert app.status == "pending"
        assert app.full_name == "John Doe"
        assert str(app) == "John Doe - Pending Review"

    def test_full_name_with_middle_initial(self):
        """Test full name property with middle initial."""
        app = MembershipApplication(
            first_name="John",
            middle_initial="Q",
            last_name="Doe",
        )
        assert app.full_name == "John Q. Doe"

    def test_full_name_with_suffix(self):
        """Test full name property with suffix."""
        app = MembershipApplication(
            first_name="John",
            last_name="Doe",
            name_suffix="Jr.",
        )
        assert app.full_name == "John Doe Jr."

    def test_can_be_approved_missing_required_fields(self):
        """Test can_be_approved returns False for missing required fields."""
        app = MembershipApplication()
        assert not app.can_be_approved()

    def test_can_be_approved_missing_agreements(self):
        """Test can_be_approved returns False without agreements."""
        app = MembershipApplication(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            # Missing agreements
        )
        assert not app.can_be_approved()

    def test_can_be_approved_valid_application(self):
        """Test can_be_approved returns True for complete application."""
        app = MembershipApplication(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        assert app.can_be_approved()

    def test_can_be_approved_rejects_incomplete_emergency_contact(self):
        app = MembershipApplication(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        assert not app.can_be_approved()

    def test_approve_application_creates_member(self):
        """Test that approving an application creates a member account."""
        # Approvals fail closed without an explicitly configured new-member
        # status (#1061 review) — never inferred from display order.
        SiteConfiguration.objects.create(
            club_name="Test Club",
            club_abbreviation="TC",
            domain_name="example.com",
            new_member_status="Probationary Member",
        )
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn to fly gliders",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        member = app.approve_application()

        assert member is not None
        assert member.username == "john.doe"  # generate_username("John", "Doe")
        assert member.email == "john@example.com"
        assert member.first_name == "John"
        assert member.last_name == "Doe"
        assert member.phone == "555-123-4567"

        # Check application status updated
        app.refresh_from_db()
        assert app.status == "approved"
        assert app.member_account == member

    def test_approve_application_rejects_existing_member_email(self):
        """An address claimed since submission prevents approval."""
        Member.objects.create_user(
            username="existing_shared_email",
            email="shared@example.com",
        )
        app = MembershipApplication.objects.create(
            first_name="Jane",
            last_name="Doe",
            email="shared@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Alex Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn to fly gliders",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        # The pre-check raises ValueError (not ValidationError) so it survives
        # the form layer and fails closed on every approval path (#1061
        # review); the email-taken check runs BEFORE status validation, so the
        # fail-closed new-member-status requirement does not mask it.
        with pytest.raises(ValueError, match="already registered"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.filter(email__iexact="shared@example.com").count() == 1

    def test_add_to_waitlist(self):
        """Test adding an application to the waitlist."""
        app = MembershipApplication.objects.create(
            first_name="Jane",
            last_name="Smith",
            email="jane@example.com",
            phone="555-123-4567",
            address_line1="456 Oak St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="John Smith",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to soar",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        app.add_to_waitlist()

        app.refresh_from_db()
        assert app.status == "waitlisted"
        assert app.waitlist_position == 1

    def test_add_to_waitlist_already_waitlisted(self):
        """Test that adding an already-waitlisted application doesn't change position.

        This prevents the bug where clicking 'Add to Waitlist' on someone already
        on the waitlist would assign them a new position (causing gaps).
        """
        # Create first waitlisted application
        app1 = MembershipApplication.objects.create(
            first_name="First",
            last_name="Person",
            email="first@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        app1.add_to_waitlist()
        assert app1.waitlist_position == 1

        # Create second waitlisted application
        app2 = MembershipApplication.objects.create(
            first_name="Second",
            last_name="Person",
            email="second@example.com",
            phone="555-123-4567",
            address_line1="456 Oak St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        app2.add_to_waitlist()
        assert app2.waitlist_position == 2

        # Try to add app1 to waitlist again - should not change position
        original_position = app1.waitlist_position
        app1.add_to_waitlist()
        app1.refresh_from_db()
        assert app1.waitlist_position == original_position  # Still position 1
        assert app1.status == "waitlisted"

        # Verify app2 still at position 2 (no gaps created)
        app2.refresh_from_db()
        assert app2.waitlist_position == 2

    def test_reject_application(self):
        """Test rejecting an application."""
        app = MembershipApplication.objects.create(
            first_name="Bob",
            last_name="Jones",
            email="bob@example.com",
            phone="555-123-4567",
            address_line1="789 Pine St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Sue Jones",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to fly",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        app.reject_application()

        app.refresh_from_db()
        assert app.status == "rejected"


@pytest.mark.django_db
class MembershipApplicationFormTests:
    """Test the membership application form."""

    def test_valid_form(self):
        """Test form validation with valid data."""
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "Jane Doe",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        form = MembershipApplicationForm(data=form_data)
        assert form.is_valid()

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("emergency_contact_relationship", "Spouse"),
            ("emergency_contact_phone", "555-987-6543"),
        ],
    )
    def test_form_requires_name_when_emergency_contact_details_are_provided(
        self, field, value
    ):
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
            field: value,
        }

        form = MembershipApplicationForm(data=form_data)

        assert not form.is_valid()
        assert "emergency_contact_name" in form.errors

    def test_missing_required_fields(self):
        """Test form validation with missing required fields."""
        form_data = {
            "first_name": "John",
            # Missing last_name and other required fields
        }

        form = MembershipApplicationForm(data=form_data)
        assert not form.is_valid()
        assert "last_name" in form.errors

    def test_invalid_email(self):
        """Test form validation with invalid email."""
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "invalid-email",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "Jane Doe",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        form = MembershipApplicationForm(data=form_data)
        assert not form.is_valid()
        assert "email" in form.errors

    def test_application_without_emergency_contact_is_valid(self):
        """Emergency contact details are optional and must not block submission."""
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "",
            "emergency_contact_relationship": "",
            "emergency_contact_phone": "",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        form = MembershipApplicationForm(data=form_data)
        assert form.is_valid()
        assert form.instance.can_be_approved()

    def test_emergency_contact_details_require_name_and_phone(self):
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        form = MembershipApplicationForm(data=form_data)

        assert not form.is_valid()
        assert "emergency_contact_name" in form.errors
        assert "emergency_contact_phone" in form.errors


class MembershipApplicationViewTests(TestCase):
    """Test membership application views."""

    def setUp(self):
        """Set up test fixtures."""
        self.client = Client()

        # Enable membership applications
        from siteconfig.models import SiteConfiguration

        if not SiteConfiguration.objects.exists():
            SiteConfiguration.objects.create(
                club_name="Test Club",
                club_abbreviation="TC",
                domain_name="testclub.com",
                membership_application_enabled=True,
                new_member_status="Probationary Member",
            )

    def _create_manager(self, username="manager", email="manager@example.com"):
        """Create and return a member manager user."""
        manager = Member.objects.create_user(
            username=username,
            email=email,
            password="testpass",
            member_manager=True,
            membership_status="Full Member",
        )
        manager._sync_groups()
        self.client.force_login(manager)
        return manager

    def _create_director(self, username="director", email="director@example.com"):
        """Create and return a director user (read-only for applications)."""
        director = Member.objects.create_user(
            username=username,
            email=email,
            password="testpass",
            director=True,
            membership_status="Full Member",
        )
        director._sync_groups()
        self.client.force_login(director)
        return director

    @override_settings(EMAIL_DEV_MODE=False)
    def test_approval_sends_account_setup_email_after_commit(self):
        self._create_manager()
        application = MembershipApplication.objects.create(
            first_name="New",
            last_name="Pilot",
            email="newpilot@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="VA",
            zip_code="22630",
            emergency_contact_name="Existing Pilot",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Learn to soar",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "members:membership_application_detail",
                    args=[application.application_id],
                ),
                {"review_action": "approve", "admin_notes": ""},
            )

        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertEqual(application.status, "approved")
        self.assertIsNotNone(application.member_account)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [application.email])
        self.assertIn("account is ready", mail.outbox[0].subject)

        with self.captureOnCommitCallbacks(execute=True):
            repeat_response = self.client.post(
                reverse(
                    "members:membership_application_detail",
                    args=[application.application_id],
                ),
                {"review_action": "approve", "admin_notes": ""},
            )

        self.assertEqual(repeat_response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

    def test_approval_persists_when_account_setup_email_fails(self):
        self._create_manager()
        application = MembershipApplication.objects.create(
            first_name="Mail",
            last_name="Failure",
            email="mailfailure@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="VA",
            zip_code="22630",
            emergency_contact_name="Existing Pilot",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Learn to soar",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        with patch(
            "members.views_applications.send_account_setup_email",
            side_effect=RuntimeError("SMTP unavailable"),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse(
                        "members:membership_application_detail",
                        args=[application.application_id],
                    ),
                    {"review_action": "approve", "admin_notes": ""},
                )

        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertEqual(application.status, "approved")
        self.assertIsNotNone(application.member_account)

    def _create_waitlisted_app(self, first_name, email):
        """Create and return a waitlisted application."""
        application = MembershipApplication.objects.create(
            first_name=first_name,
            last_name="Test",
            email=email,
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact Person",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        application.add_to_waitlist()
        return application

    def test_application_form_get(self):
        """Test GET request to application form."""
        response = self.client.get(
            reverse("members:membership_application"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Membership Application")

    def test_application_form_post_valid(self):
        """Test POST request with valid application data."""
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "country": "USA",
            "emergency_contact_name": "Jane Doe",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to learn gliding",
            "glider_rating": "none",
            "total_flight_hours": 0,
            "glider_flight_hours": 0,
            "recent_flight_hours": 0,
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        # Test form validation directly first
        from members.forms_applications import MembershipApplicationForm

        form = MembershipApplicationForm(data=form_data)
        if not form.is_valid():
            print(f"Form errors: {form.errors}")
            for field, errors in form.errors.items():
                print(f"Field {field}: {errors}")

        response = self.client.post(
            reverse("members:membership_application"), form_data, follow=True
        )
        print(f"Response status: {response.status_code}")

        # Check if any applications were created
        apps = MembershipApplication.objects.all()
        print(f"Applications created: {apps.count()}")
        for app in apps:
            print(f"App: {app.email} - {app.first_name} {app.last_name}")

        self.assertEqual(response.status_code, 200)  # Success page

        # Check application was created
        if apps.count() > 0:
            app = MembershipApplication.objects.get(email="john@example.com")
            self.assertEqual(app.first_name, "John")
            self.assertEqual(app.status, "pending")
        else:
            self.fail("No applications were created")

    def test_application_form_post_invalid(self):
        """Test POST request with invalid data."""
        form_data = {
            "first_name": "John",
            # Missing required fields
        }

        response = self.client.post(
            reverse("members:membership_application"), form_data, follow=True
        )
        self.assertEqual(response.status_code, 200)  # Form re-rendered with errors
        self.assertContains(response, "This field is required")

    def test_multiple_validation_errors_shown_together(self):
        """Test that multiple validation errors are shown at once, not one at a time.

        This is a regression test for issue #303 where form errors appeared one
        at a time instead of all together.
        """
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "Jane Doe",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to learn gliding",
            # Intentionally omit all three agreement checkboxes
            "agrees_to_terms": False,
            "agrees_to_safety_rules": False,
            "agrees_to_financial_obligations": False,
        }

        form = MembershipApplicationForm(data=form_data)
        self.assertFalse(form.is_valid())

        # All three errors should be present at once
        self.assertIn("agrees_to_terms", form.errors)
        self.assertIn("agrees_to_safety_rules", form.errors)
        self.assertIn("agrees_to_financial_obligations", form.errors)

    def test_conditional_field_errors_shown_together(self):
        """Test that multiple conditional field errors are shown at once.

        This is a regression test for issue #303. When checkboxes for insurance
        rejection, club rejection, and aviation incidents are checked but the
        detail fields are left empty, all errors should appear together.
        """
        form_data = {
            "first_name": "John",
            "last_name": "Doe",
            "email": "john@example.com",
            "phone": "555-123-4567",
            "address_line1": "123 Main St",
            "city": "Anytown",
            "state": "CA",
            "zip_code": "12345",
            "emergency_contact_name": "Jane Doe",
            "emergency_contact_relationship": "Spouse",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to learn gliding",
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
            # Check all three conditional checkboxes but leave details empty
            "insurance_rejection_history": True,
            "insurance_rejection_details": "",
            "club_rejection_history": True,
            "club_rejection_details": "",
            "aviation_incidents": True,
            "aviation_incident_details": "",
        }

        form = MembershipApplicationForm(data=form_data)
        self.assertFalse(form.is_valid())

        # All three conditional field errors should be present at once
        self.assertIn("insurance_rejection_details", form.errors)
        self.assertIn("club_rejection_details", form.errors)
        self.assertIn("aviation_incident_details", form.errors)

    def test_application_status_view_valid_id(self):
        """Test application status view with valid ID."""
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        response = self.client.get(
            reverse("members:membership_application_status", args=[app.application_id]),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hello John,")
        self.assertContains(response, "Pending Review")

    def test_application_status_view_invalid_id(self):
        """Test application status view with invalid ID."""
        import uuid

        response = self.client.get(
            reverse("members:membership_application_status", args=[uuid.uuid4()])
        )
        self.assertEqual(response.status_code, 404)

    def test_application_uuid_alone_cannot_withdraw_application(self):
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        response = self.client.post(
            reverse("members:membership_application_status", args=[app.application_id]),
            {"action": "withdraw"},
        )

        self.assertEqual(response.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")

    def test_signed_withdrawal_token_can_withdraw_application(self):
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        response = self.client.post(
            reverse("members:membership_application_status", args=[app.application_id]),
            {
                "action": "withdraw",
                "withdrawal_token": _application_withdrawal_token(app),
            },
        )

        self.assertEqual(response.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, "withdrawn")

    def test_withdrawal_token_rejected_after_application_reviewed(self):
        # A token issued while the application was pending must not withdraw
        # it once a reviewer has approved it in the meantime: the status
        # check on submission fails closed, before any withdrawal happens.
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        token = _application_withdrawal_token(app)
        MembershipApplication.objects.filter(pk=app.pk).update(status="approved")

        response = self.client.post(
            reverse("members:membership_application_status", args=[app.application_id]),
            {"action": "withdraw", "withdrawal_token": token},
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("cannot be withdrawn with the supplied authorization", text)

    def test_withdrawal_recheck_blocks_status_changed_before_lock(self):
        # Between the view's initial read and the row-locked recheck, a
        # reviewer may close the application. The locked read must win: no
        # withdrawal happens and the applicant is told the link went stale.
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        token = _application_withdrawal_token(app)
        # The initial read sees the application as still pending (the link
        # was valid when issued), while the row-locked recheck sees it
        # approved — as it would if a reviewer's commit landed between the
        # two reads.
        locked_view = MembershipApplication.objects.get(pk=app.pk)
        locked_view.status = "approved"
        locked_queryset = Mock()
        locked_queryset.get.return_value = locked_view

        with patch.object(
            MembershipApplication.objects,
            "select_for_update",
            return_value=locked_queryset,
        ):
            response = self.client.post(
                reverse(
                    "members:membership_application_status",
                    args=[app.application_id],
                ),
                {"action": "withdraw", "withdrawal_token": token},
                follow=True,
            )

        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("no longer available for withdrawal", text)

    @override_settings(
        EMAIL_DEV_MODE=True,
        EMAIL_DEV_MODE_REDIRECT_TO="qa@example.com",
    )
    def test_matching_email_can_request_a_fresh_withdrawal_link(self):
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        response = self.client.post(
            reverse("members:membership_application_status", args=[app.application_id]),
            {
                "action": "request_withdrawal_link",
                "email": " JOHN@example.com ",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["qa@example.com"])
        self.assertIn("withdrawal link", mail.outbox[0].subject.lower())
        self.assertIn(app.email, mail.outbox[0].subject)
        self.assertContains(response, "If the email matches an eligible application")
        self.assertNotContains(response, app.email)

        match = re.search(r"https?://\S+", str(mail.outbox[0].body))
        assert match is not None
        withdrawal_url = match.group(0)
        token = parse_qs(urlsplit(withdrawal_url).query)["withdrawal_token"][0]
        status_response = self.client.get(
            reverse("members:membership_application_status", args=[app.application_id]),
            {"withdrawal_token": token},
        )
        self.assertTrue(status_response.context["can_withdraw"])

    def test_nonmatching_email_does_not_send_withdrawal_link(self):
        app = MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        response = self.client.post(
            reverse("members:membership_application_status", args=[app.application_id]),
            {
                "action": "request_withdrawal_link",
                "email": "someone-else@example.com",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(response, "If the email matches an eligible application")
        self.assertNotContains(response, app.email)

    def test_waitlist_view(self):
        """Test the waitlist view."""
        self._create_manager()

        # Create some waitlisted applications
        for i in range(3):
            self._create_waitlisted_app(f"Person{i}", f"person{i}@example.com")

        response = self.client.get(reverse("members:membership_waitlist"), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Membership Waitlist")
        self.assertContains(response, "Person0 Test")
        self.assertContains(response, "Person1 Test")
        self.assertContains(response, "Person2 Test")

    def test_director_can_view_applications_list(self):
        """Directors can view membership applications list in read-only mode."""
        self._create_director()
        MembershipApplication.objects.create(
            first_name="ListView",
            last_name="Test",
            email="listview@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact Person",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        response = self.client.get(
            reverse("members:membership_applications_list"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Membership Applications")
        self.assertNotContains(response, 'title="Review"')

    def test_applications_list_shows_mobile_first_formatted_phone(self):
        """Issue #1174: list shows the applicant's mobile, mobile-first, formatted."""
        self._create_manager()
        MembershipApplication.objects.create(
            first_name="Mobile",
            last_name="Pref",
            email="mobilepref@example.com",
            phone="5551234567",
            mobile_phone="5559876543",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact Person",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        response = self.client.get(
            reverse("members:membership_applications_list"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "+1 555-987-6543")
        self.assertNotContains(response, "5551234567")

    def test_director_can_view_application_detail(self):
        """Directors can view membership application details in read-only mode."""
        self._create_director()
        application = self._create_waitlisted_app(
            "DirectorView", "directorview@example.com"
        )
        response = self.client.get(
            reverse(
                "members:membership_application_detail",
                args=[application.application_id],
            ),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Application Review")
        self.assertContains(response, "Read-Only Director View")

    def test_application_detail_shows_mobile_first_formatted_phone(self):
        """Issue #1174: detail shows the applicant's mobile, formatted, in tel:."""
        self._create_manager()
        application = MembershipApplication.objects.create(
            first_name="Mobile",
            last_name="Detail",
            email="mobiledetail@example.com",
            phone="5551234567",
            mobile_phone="5559876543",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact Person",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        response = self.client.get(
            reverse(
                "members:membership_application_detail",
                args=[application.application_id],
            ),
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "+1 555-987-6543")
        self.assertContains(response, 'href="tel:5559876543"')
        self.assertNotContains(response, ">5551234567<")

    def test_director_can_view_waitlist(self):
        """Directors can view waitlist status in read-only mode."""
        self._create_director()
        self._create_waitlisted_app("WaitlistRead", "waitlistread@example.com")
        response = self.client.get(reverse("members:membership_waitlist"), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Membership Waitlist")
        self.assertContains(response, "read-only access")

    def test_director_cannot_modify_application_review(self):
        """Directors cannot submit review actions on applications."""
        self._create_director()
        application = self._create_waitlisted_app("NoModify", "nomodify@example.com")
        response = self.client.post(
            reverse(
                "members:membership_application_detail",
                args=[application.application_id],
            ),
            {
                "review_action": "reject",
                "admin_notes": "Should be blocked",
            },
        )
        self.assertEqual(response.status_code, 403)

        application.refresh_from_db()
        self.assertEqual(application.status, "waitlisted")

    def test_director_cannot_reorder_waitlist(self):
        """Directors cannot submit waitlist reorder actions."""
        self._create_director()
        app1 = self._create_waitlisted_app("First", "firstro@example.com")
        app2 = self._create_waitlisted_app("Second", "secondro@example.com")
        response = self.client.post(
            reverse("members:membership_waitlist"),
            {"action": "move_to_top", "application_id": app2.application_id},
        )
        self.assertEqual(response.status_code, 403)

        app1.refresh_from_db()
        app2.refresh_from_db()
        self.assertEqual(app1.waitlist_position, 1)
        self.assertEqual(app2.waitlist_position, 2)

    def test_webmaster_and_superuser_can_view_and_modify_waitlist(self):
        """Webmasters and superusers retain the full application workflow."""
        for username, is_superuser in (
            ("webmaster-reviewer", False),
            ("superuser-reviewer", True),
        ):
            with self.subTest(username=username):
                if is_superuser:
                    reviewer = Member.objects.create_superuser(
                        username=username,
                        email=f"{username}@example.com",
                        password="testpass",
                    )
                else:
                    reviewer = Member.objects.create_user(
                        username=username,
                        email=f"{username}@example.com",
                        password="testpass",
                        membership_status="Full Member",
                        webmaster=True,
                    )
                    reviewer._sync_groups()
                self.client.force_login(reviewer)

                first = self._create_waitlisted_app(
                    f"{username} First", f"{username}-first@example.com"
                )
                second = self._create_waitlisted_app(
                    f"{username} Second", f"{username}-second@example.com"
                )
                first_position = first.waitlist_position

                list_response = self.client.get(
                    reverse("members:membership_applications_list")
                )
                self.assertEqual(list_response.status_code, 200)

                response = self.client.post(
                    reverse("members:membership_waitlist"),
                    {"action": "move_to_top", "application_id": second.application_id},
                )

                self.assertEqual(response.status_code, 302)
                first.refresh_from_db()
                second.refresh_from_db()
                self.assertEqual(second.waitlist_position, 1)
                self.assertEqual(first.waitlist_position, first_position + 1)

    def test_anonymous_user_is_redirected_from_application_management(self):
        response = self.client.get(reverse("members:membership_applications_list"))

        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_staff_alone_is_denied_but_member_manager_role_group_is_allowed(self):
        """Django staff status alone grants no access, but the canonical
        "Member Managers" role group holds the ``view_membership_applications``
        permission (granted in migration 0057_authorization_capabilities), so
        group membership does grant access.
        """
        staff = Member.objects.create_user(
            username="application-staff-only",
            membership_status="Full Member",
            is_staff=True,
        )
        grouped = Member.objects.create_user(
            username="application-group-only",
            membership_status="Full Member",
        )
        grouped.groups.add(Group.objects.get(name="Member Managers"))

        with self.subTest(member="staff-alone"):
            self.client.force_login(staff)
            response = self.client.get(reverse("members:membership_applications_list"))
            self.assertEqual(response.status_code, 403)

        with self.subTest(member="member-managers-group"):
            self.client.force_login(grouped)
            response = self.client.get(reverse("members:membership_applications_list"))
            self.assertEqual(response.status_code, 200)

    def test_inactive_manager_cannot_access_application_management(self):
        manager = Member.objects.create_user(
            username="inactive-application-manager",
            membership_status="Inactive Member",
            member_manager=True,
        )
        self.client.force_login(manager)

        response = self.client.get(reverse("members:membership_applications_list"))

        # Member.save() deactivates inactive statuses; Django will not
        # authenticate the account, so the login gate redirects first.
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_regular_member_cannot_view_membership_applications(self):
        """Active members without elevated roles cannot view membership applications."""
        regular_member = Member.objects.create_user(
            username="regular",
            email="regular@example.com",
            password="testpass",
            membership_status="Full Member",
        )
        self.client.force_login(regular_member)

        response = self.client.get(reverse("members:membership_applications_list"))
        self.assertEqual(response.status_code, 403)

    def test_waitlist_move_to_top(self):
        """Test moving an applicant to the top of the waitlist."""
        self._create_manager()

        # Create waitlisted applications
        apps = []
        for i in range(5):
            app = self._create_waitlisted_app(f"Person{i}", f"person{i}@example.com")
            apps.append(app)

        # Verify initial positions
        for i, app in enumerate(apps):
            app.refresh_from_db()
            self.assertEqual(app.waitlist_position, i + 1)

        # Move Person4 (position 5) to the top
        response = self.client.post(
            reverse("members:membership_waitlist"),
            {"action": "move_to_top", "application_id": apps[4].application_id},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        # Verify new positions - Person4 should be at position 1
        apps[4].refresh_from_db()
        self.assertEqual(apps[4].waitlist_position, 1)

        # All others should have shifted down by 1
        for i in range(4):
            apps[i].refresh_from_db()
            self.assertEqual(apps[i].waitlist_position, i + 2)

    def test_waitlist_move_to_bottom(self):
        """Test moving an applicant to the bottom of the waitlist."""
        self._create_manager()

        # Create waitlisted applications
        apps = []
        for i in range(5):
            app = self._create_waitlisted_app(f"Person{i}", f"person{i}@example.com")
            apps.append(app)

        # Move Person0 (position 1) to the bottom
        response = self.client.post(
            reverse("members:membership_waitlist"),
            {"action": "move_to_bottom", "application_id": apps[0].application_id},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        # Verify new positions - Person0 should be at position 5
        apps[0].refresh_from_db()
        self.assertEqual(apps[0].waitlist_position, 5)

        # All others should have shifted up by 1
        for i in range(1, 5):
            apps[i].refresh_from_db()
            self.assertEqual(apps[i].waitlist_position, i)

    def test_waitlist_move_to_top_already_at_top(self):
        """Test moving an applicant to top when already at position 1."""
        self._create_manager()

        # Create a single waitlisted application
        application = self._create_waitlisted_app("Person0", "person0@example.com")

        # Try to move to top when already at position 1
        response = self.client.post(
            reverse("members:membership_waitlist"),
            {"action": "move_to_top", "application_id": application.application_id},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        # Position should remain at 1
        application.refresh_from_db()
        self.assertEqual(application.waitlist_position, 1)

        # Should show info message about already being at top
        self.assertContains(response, "already at the top")

    def test_waitlist_move_to_bottom_already_at_bottom(self):
        """Test moving an applicant to bottom when already at last position."""
        self._create_manager()

        # Create two waitlisted applications
        self._create_waitlisted_app("Person0", "person0@example.com")
        app2 = self._create_waitlisted_app("Person1", "person1@example.com")

        # Try to move app2 (position 2, the last position) to bottom
        response = self.client.post(
            reverse("members:membership_waitlist"),
            {"action": "move_to_bottom", "application_id": app2.application_id},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        # Position should remain at 2
        app2.refresh_from_db()
        self.assertEqual(app2.waitlist_position, 2)

        # Should show info message about already being at bottom
        self.assertContains(response, "already at the bottom")

    def test_save_notes_without_status_change(self):
        """Test that the 'Save Notes' action saves notes without changing status."""
        self._create_manager()

        # Create a pending application
        application = MembershipApplication.objects.create(
            first_name="Test",
            last_name="Applicant",
            email="test@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact Person",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Test",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )
        original_status = application.status

        # Save notes via the review action
        response = self.client.post(
            reverse(
                "members:membership_application_detail",
                args=[application.application_id],
            ),
            {
                "review_action": "save_notes",
                "admin_notes": "These are my private notes about this applicant.",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Notes saved successfully")

        # Verify notes were saved but status unchanged
        application.refresh_from_db()
        self.assertEqual(
            application.admin_notes, "These are my private notes about this applicant."
        )
        self.assertEqual(application.status, original_status)

    def test_review_legacy_application_with_partial_emergency_contact(self):
        """Review actions should work for records predating contact completeness validation."""
        self._create_manager()

        for action, expected_status in (
            ("save_notes", "pending"),
            ("need_info", "additional_info_needed"),
        ):
            with self.subTest(action=action):
                application = MembershipApplication.objects.create(
                    first_name="Legacy",
                    last_name="Applicant",
                    email=f"legacy-{action}@example.com",
                    phone="555-123-4567",
                    address_line1="123 Main St",
                    city="Anytown",
                    state="CA",
                    zip_code="12345",
                    emergency_contact_name="Legacy Contact",
                    emergency_contact_phone="555-987-6543",
                    soaring_goals="Test",
                    agrees_to_terms=True,
                    agrees_to_safety_rules=True,
                    agrees_to_financial_obligations=True,
                )

                response = self.client.post(
                    reverse(
                        "members:membership_application_detail",
                        args=[application.application_id],
                    ),
                    {
                        "review_action": action,
                        "admin_notes": "Follow up with the applicant.",
                    },
                    follow=True,
                )

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Follow up with the applicant.")
                application.refresh_from_db()
                self.assertEqual(application.status, expected_status)
                self.assertEqual(
                    application.admin_notes, "Follow up with the applicant."
                )

    def test_add_to_waitlist_already_waitlisted_keeps_position(self):
        """Test that clicking 'Add to Waitlist' on someone already waitlisted doesn't change position.

        This regression test prevents the bug where clicking 'Add to Waitlist'
        on someone already on the waitlist would assign them a new position
        (e.g., position 3 → position 4), causing gaps in the waitlist numbering.
        """
        self._create_manager()

        # Create two waitlisted applications
        app1 = self._create_waitlisted_app("First", "first@example.com")
        app2 = self._create_waitlisted_app("Second", "second@example.com")

        self.assertEqual(app1.waitlist_position, 1)
        self.assertEqual(app2.waitlist_position, 2)

        # Try to "Add to Waitlist" again on app1 (who is already at position 1)
        response = self.client.post(
            reverse(
                "members:membership_application_detail",
                args=[app1.application_id],
            ),
            {
                "review_action": "waitlist",
                "admin_notes": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        # app1 should still be at position 1, NOT moved to position 3
        app1.refresh_from_db()
        self.assertEqual(app1.waitlist_position, 1)
        self.assertEqual(app1.status, "waitlisted")

        # app2 should still be at position 2
        app2.refresh_from_db()
        self.assertEqual(app2.waitlist_position, 2)

    def test_is_pilot_property(self):
        """Test the is_pilot property correctly identifies pilots."""
        # Non-pilot: no certificates, glider_rating='none'
        app = MembershipApplication.objects.create(
            first_name="Non",
            last_name="Pilot",
            email="nonpilot@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Learn to fly",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            has_private_pilot=False,
            has_commercial_pilot=False,
            has_cfi=False,
            glider_rating="none",
        )
        self.assertFalse(app.is_pilot)

        # Pilot with private certificate
        app.has_private_pilot = True
        app.save()
        self.assertTrue(app.is_pilot)

        # Reset and test glider rating
        app.has_private_pilot = False
        app.glider_rating = "private"
        app.save()
        self.assertTrue(app.is_pilot)

        # Test commercial pilot certificate
        app.glider_rating = "none"
        app.has_commercial_pilot = True
        app.save()
        self.assertTrue(app.is_pilot)

        # Test CFI certificate
        app.has_commercial_pilot = False
        app.has_cfi = True
        app.save()
        self.assertTrue(app.is_pilot)

        # Test student glider rating
        app.has_cfi = False
        app.glider_rating = "student"
        app.save()
        self.assertTrue(app.is_pilot)

        # Test transition glider rating
        app.glider_rating = "transition"
        app.save()
        self.assertTrue(app.is_pilot)

        # Test commercial glider rating
        app.glider_rating = "commercial"
        app.save()
        self.assertTrue(app.is_pilot)

        # Test foreign pilot rating
        app.glider_rating = "foreign"
        app.save()
        self.assertTrue(app.is_pilot)

    def test_has_soaring_experience_property(self):
        """Test the has_soaring_experience property."""
        app = MembershipApplication.objects.create(
            first_name="Test",
            last_name="Pilot",
            email="testpilot@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Contact",
            emergency_contact_relationship="Friend",
            emergency_contact_phone="555-987-6543",
            soaring_goals="Learn to fly",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
            glider_flight_hours=0,
        )
        self.assertFalse(app.has_soaring_experience)

        # Set some hours
        app.glider_flight_hours = 50
        app.save()
        self.assertTrue(app.has_soaring_experience)


@pytest.mark.django_db
class MembershipApplicationAdminTests:
    """Test admin functionality for membership applications."""

    def test_admin_can_view_applications(self):
        """Test that admin users can view applications."""
        # Create admin user
        admin_user = Member.objects.create_user(
            username="admin",
            email="admin@example.com",
            password="testpass",
            is_superuser=True,
            is_staff=True,
            membership_status="Full Member",
        )

        # Create application
        MembershipApplication.objects.create(
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn gliding",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("members:membership_applications_list"))
        assert response.status_code == 200
        assert "John Doe" in response.content.decode()


@pytest.mark.django_db
class MembershipApplicationIntegrationTests:
    """Integration tests for the complete membership application workflow."""

    def test_complete_application_workflow(self):
        """Test the complete workflow from application to approval."""
        _ensure_new_member_status_config()
        # Create a member manager who can review applications
        manager = Member.objects.create_user(
            username="manager",
            email="manager@example.com",
            password="testpass",
            member_manager=True,
            membership_status="Full Member",
        )
        manager._sync_groups()

        # Submit application
        app_data = {
            "first_name": "Alice",
            "last_name": "Smith",
            "email": "alice@example.com",
            "phone": "555-123-4567",
            "address_line1": "456 Oak Ave",
            "city": "Springfield",
            "state": "IL",
            "zip_code": "62701",
            "emergency_contact_name": "Bob Smith",
            "emergency_contact_relationship": "Husband",
            "emergency_contact_phone": "555-987-6543",
            "soaring_goals": "I want to become a skilled glider pilot",
            "pilot_certificate_number": "1234567",
            "glider_rating": "student",
            "total_flight_hours": 25,
            "glider_flight_hours": 5,
            "agrees_to_terms": True,
            "agrees_to_safety_rules": True,
            "agrees_to_financial_obligations": True,
        }

        client = Client()
        response = client.post(reverse("members:membership_application"), app_data)
        assert response.status_code == 302  # Success redirect

        # Verify application was created
        app = MembershipApplication.objects.get(email="alice@example.com")
        assert app.status == "pending"
        assert app.can_be_approved() is True

        # Manager reviews and approves application
        member = app.approve_application(reviewed_by=manager)

        # Verify member account was created correctly
        assert member.username == "alice@example.com"
        assert member.email == "alice@example.com"
        assert member.first_name == "Alice"
        assert member.last_name == "Smith"
        assert member.pilot_certificate_number == "1234567"
        assert member.glider_rating == "student"

        # Verify application status updated
        app.refresh_from_db()
        assert app.status == "approved"
        assert app.member_account == member
        assert app.reviewed_by == manager
        assert app.reviewed_at is not None


class ApprovalBlankSSANumberTests(TestCase):
    """SSA_member_number is unique, so blank applicant values must become NULL."""

    def setUp(self):
        _ensure_new_member_status_config()

    def _make_application(self, first_name, email):
        return MembershipApplication.objects.create(
            first_name=first_name,
            last_name="Tester",
            email=email,
            phone="555-123-4567",
            address_line1="123 Main St",
            city="Anytown",
            state="CA",
            zip_code="12345",
            emergency_contact_name="Jane Doe",
            emergency_contact_relationship="Spouse",
            emergency_contact_phone="555-987-6543",
            soaring_goals="I want to learn to fly gliders",
            ssa_member_number="",
            agrees_to_terms=True,
            agrees_to_safety_rules=True,
            agrees_to_financial_obligations=True,
        )

    def test_approving_multiple_applicants_with_blank_ssa_number(self):
        first = self._make_application("Ann", "ann@example.com").approve_application()
        second = self._make_application("Bob", "bob@example.com").approve_application()

        self.assertIsNone(first.SSA_member_number)
        self.assertIsNone(second.SSA_member_number)


def _valid_application_form_data(**contact_data):
    return {
        "first_name": "John",
        "last_name": "Doe",
        "email": "john@example.com",
        "phone": "555-123-4567",
        "address_line1": "123 Main St",
        "city": "Anytown",
        "state": "CA",
        "zip_code": "12345",
        "soaring_goals": "I want to learn gliding",
        "agrees_to_terms": True,
        "agrees_to_safety_rules": True,
        "agrees_to_financial_obligations": True,
        "emergency_contact_name": "Jane Doe",
        "emergency_contact_relationship": "Spouse",
        "emergency_contact_phone": "555-987-6543",
        **contact_data,
    }


EMERGENCY_CONTACT_FIELDS = (
    "emergency_contact_name",
    "emergency_contact_relationship",
    "emergency_contact_phone",
)


def _set_require_emergency_contact(required):
    from siteconfig.models import SiteConfiguration

    SiteConfiguration.objects.all().delete()
    SiteConfiguration.objects.create(
        club_name="Test Club",
        club_abbreviation="TC",
        domain_name="testclub.com",
        membership_application_require_emergency_contact=required,
        new_member_status="Probationary Member",
    )


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
def test_complete_emergency_contact_is_valid(required):
    _set_require_emergency_contact(required)
    form = MembershipApplicationForm(data=_valid_application_form_data())

    assert form.is_valid(), form.errors


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False], ids=["required", "optional"])
@pytest.mark.parametrize(
    "blank_fields",
    [
        set(combo)
        for size in range(1, len(EMERGENCY_CONTACT_FIELDS) + 1)
        for combo in itertools.combinations(EMERGENCY_CONTACT_FIELDS, size)
    ],
    ids=lambda fields: "+".join(
        sorted(f.removeprefix("emergency_contact_") for f in fields)
    ),
)
def test_incomplete_emergency_contact(blank_fields, required):
    """A partial contact is always rejected; a fully blank one only when required."""
    _set_require_emergency_contact(required)
    form = MembershipApplicationForm(
        data=_valid_application_form_data(**dict.fromkeys(blank_fields, ""))
    )

    if not required and blank_fields == set(EMERGENCY_CONTACT_FIELDS):
        assert form.is_valid(), form.errors
    else:
        assert not form.is_valid()
        assert set(form.errors) == blank_fields


@pytest.mark.django_db
def test_non_us_form_allows_blank_state_and_zip():
    form_data = {
        "first_name": "Jane",
        "last_name": "Doe",
        "email": "jane@example.com",
        "phone": "555-123-4567",
        "address_line1": "1-2-3 Ginza",
        "city": "Tokyo",
        "country": "JPN",
        "state": "",
        "zip_code": "",
        "soaring_goals": "I want to learn gliding",
        "agrees_to_terms": True,
        "agrees_to_safety_rules": True,
        "agrees_to_financial_obligations": True,
    }

    form = MembershipApplicationForm(data=form_data)

    assert form.is_valid(), form.errors
    assert form.instance.can_be_approved()


@pytest.mark.django_db
def test_membership_application_accepts_an_existing_member_email():
    """Returning members (or re-registrants) may submit with their existing address.

    The SSA-conflict reuse path on the review side links a new application to
    the existing member instead of blocking submission at the form level.
    """
    Member.objects.create_user(
        username="existing_application_email",
        email="john@example.com",
    )

    form = MembershipApplicationForm(data=_valid_application_form_data())

    assert form.is_valid(), form.errors
    assert form.cleaned_data["email"] == "john@example.com"


@pytest.mark.django_db
def test_membership_application_rejects_duplicate_pending_application():
    """The pending-application duplicate check still fires."""
    MembershipApplication.objects.create(
        **_valid_application_form_data(),
        status="pending",
    )

    form = MembershipApplicationForm(data=_valid_application_form_data())

    assert not form.is_valid()
    assert "already a pending membership application" in str(form.errors["email"])


@pytest.mark.django_db
def test_model_rejects_partial_emergency_contact():
    app = MembershipApplication(
        **_valid_application_form_data(emergency_contact_relationship="")
    )

    with pytest.raises(ValidationError) as exc_info:
        app.full_clean()

    assert "emergency_contact_relationship" in exc_info.value.message_dict


@pytest.mark.django_db
def test_partial_emergency_contact_cannot_be_approved():
    app = MembershipApplication(
        **_valid_application_form_data(emergency_contact_relationship="")
    )

    assert not app.can_be_approved()
    with pytest.raises(ValueError, match="cannot be approved"):
        app.approve_application()


def test_every_application_country_has_a_member_code():
    codes = {code for code, _ in MembershipApplicationForm.COUNTRY_CHOICES}

    assert codes - {"OTHER"} <= COUNTRY_CODE_TO_MEMBER.keys()


def _ensure_new_member_status_config():
    """Guarantee a SiteConfiguration exists with an explicit new-member status.

    Approvals fail closed without one (#1061 review): they never guess an
    initial status from display order. "Probationary Member" is seeded and
    active by the siteconfig data migrations, so it is a valid pick here.
    """
    from siteconfig.models import SiteConfiguration

    if not SiteConfiguration.objects.exists():
        SiteConfiguration.objects.create(
            club_name="Test Club",
            club_abbreviation="TC",
            domain_name="testclub.com",
            new_member_status="Probationary Member",
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "country, member_country",
    [("USA", "US"), ("JPN", "JP"), ("GBR", "GB"), ("OTHER", "")],
)
def test_approved_member_keeps_applicant_country(country, member_country):
    _ensure_new_member_status_config()
    app = MembershipApplication.objects.create(
        **_valid_application_form_data(country=country)
    )

    member = app.approve_application()

    member.refresh_from_db()
    assert member.country == member_country


@pytest.mark.django_db
def test_approved_member_address_holds_only_street_lines():
    _ensure_new_member_status_config()
    app = MembershipApplication.objects.create(
        **_valid_application_form_data(address_line2="Apt 4")
    )

    member = app.approve_application()

    member.refresh_from_db()
    assert member.address == "123 Main St\nApt 4"
    assert (member.city, member.state_code, member.zip_code) == (
        "Anytown",
        "CA",
        "12345",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "country, state, state_code, state_freeform",
    [
        ("USA", "va", "VA", ""),
        # #1227: spelled-out US state names now resolve to the code on
        # transfer instead of landing in state_freeform.
        ("USA", "Virginia", "VA", ""),
        ("USA", " maryland ", "MD", ""),
        ("CAN", "Ontario", "", "Ontario"),
        # "WA" is a US state code, but here it means Western Australia.
        ("AUS", "WA", "", "WA"),
        ("JPN", "", "", ""),
    ],
)
def test_approved_member_state(country, state, state_code, state_freeform):
    _ensure_new_member_status_config()
    app = MembershipApplication.objects.create(
        **_valid_application_form_data(country=country, state=state)
    )

    member = app.approve_application()

    member.refresh_from_db()
    assert (member.state_code, member.state_freeform) == (state_code, state_freeform)


# ---------------------------------------------------------------------------
# Issue #1061: SSA-number conflict detection and reuse of existing members
# ---------------------------------------------------------------------------


def _make_conflict_application(**overrides):
    """A complete, approvable application carrying SSA member number '1061'."""
    defaults = dict(
        first_name="John",
        last_name="Doe",
        email="john.doe1061@example.com",
        phone="555-123-4567",
        address_line1="123 Main St",
        city="Anytown",
        state="CA",
        zip_code="12345",
        emergency_contact_name="Jane Doe",
        emergency_contact_relationship="Spouse",
        emergency_contact_phone="555-987-6543",
        soaring_goals="I want to learn to fly gliders",
        ssa_member_number="1061",
        agrees_to_terms=True,
        agrees_to_safety_rules=True,
        agrees_to_financial_obligations=True,
    )
    defaults.update(overrides)
    return MembershipApplication.objects.create(**defaults)


def _make_existing_member(**overrides):
    """An existing (historical, inactive) member holding SSA number '1061'."""
    defaults = dict(
        username="historical.doe",
        email="hist.doe@example.com",
        first_name="John",
        last_name="Doe",
        password="old-password-hash",
        SSA_member_number="1061",
        phone="555-000-0000",
        membership_status="Non-Member",
    )
    defaults.update(overrides)
    return Member.objects.create_user(**defaults)


class SSAMemberConflictModelTests(TestCase):
    """Approval detects SSA conflicts before creating anything (#1061)."""

    def setUp(self):
        _ensure_new_member_status_config()

    def test_non_conflicting_ssa_number_creates_member(self):
        app = _make_conflict_application(ssa_member_number="9999")

        member = app.approve_application()

        assert member.SSA_member_number == "9999"
        assert Member.objects.count() == 1

    def test_conflict_raises_and_creates_nothing(self):
        existing = _make_existing_member()
        app = _make_conflict_application()

        with pytest.raises(SSAMemberConflict) as exc_info:
            app.approve_application()

        assert exc_info.value.member.pk == existing.pk
        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.count() == 1

    def test_find_member_by_ssa_number_strips_and_matches_case_insensitively(self):
        existing = _make_existing_member(SSA_member_number="abc-123")

        assert find_member_by_ssa_number(" abc-123 ") == existing
        assert find_member_by_ssa_number("ABC-123") == existing
        assert find_member_by_ssa_number("") is None
        assert find_member_by_ssa_number(None) is None

    def test_find_member_by_ssa_number_includes_inactive_members(self):
        existing = _make_existing_member()

        # A "Non-Member" record is not an active membership...
        assert existing.is_active is False
        # ...but it must still be found as a conflict.
        found = find_member_by_ssa_number("1061")
        assert found is not None
        assert found.pk == existing.pk

    def test_confirmed_reuse_preserves_member_and_applies_contact(self):
        # towpilot, not instructor: an instructor account auto-derives
        # is_staff, and an inactive staff account is a protected identity
        # the reuse path refuses to modify (#1061 review).
        existing = _make_existing_member(
            mobile_phone="555-222-2222",
            city="Oldtown",
            towpilot=True,
        )
        existing_password = Member.objects.get(pk=existing.pk).password
        app = _make_conflict_application()  # mobile_phone blank, phone nonblank

        member = app.approve_application(confirm_existing_member=True)

        # Same record: ID, credentials and role flags are untouched.
        assert member.pk == existing.pk
        assert member.username == "historical.doe"
        assert Member.objects.get(pk=member.pk).password == existing_password
        assert member.towpilot is True
        # Reactivated with the configured new-member status.
        assert member.is_active is True
        assert member.membership_status == resolve_new_member_status()
        # Nonblank application values are applied...
        assert member.phone == "555-123-4567"
        assert member.city == "Anytown"
        # ...but blank application values never erase member data.
        assert member.mobile_phone == "555-222-2222"
        assert Member.objects.count() == 1

        app.refresh_from_db()
        assert app.status == "approved"
        assert app.member_account_id == existing.pk

    def test_reuse_applies_application_rating_over_member_none(self):
        # A historical member recorded with glider_rating "none" has no
        # rating to preserve: like a blank, it must not block the
        # application's actual rating from being applied on reuse (#1061
        # review).
        existing = _make_existing_member(glider_rating="none")
        # A rated application carries its FAA certificate number (#1227:
        # US pilot ratings without one can no longer be approved).
        app = _make_conflict_application(
            glider_rating="private", pilot_certificate_number="12345"
        )

        member = app.approve_application(confirm_existing_member=True)

        assert member.pk == existing.pk
        assert member.glider_rating == "private"

    def test_reuse_keeps_real_member_rating_over_application_rating(self):
        # The complement: a rating the member actually holds is never
        # overwritten by a lower application rating on reuse.
        existing = _make_existing_member(glider_rating="commercial")
        app = _make_conflict_application(
            glider_rating="private", pilot_certificate_number="12345"
        )

        member = app.approve_application(confirm_existing_member=True)

        assert member.pk == existing.pk
        assert member.glider_rating == "commercial"

    def test_reuse_updates_existing_emergency_contact_without_duplicating(self):
        existing = _make_existing_member()
        # Same person (case/whitespace-insensitive name match), possibly
        # stale details: the sync must update this row in place.
        EmergencyContact.objects.create(
            member=existing,
            name="  jane doe ",
            relationship="Kin",
            mobile_phone="555-111-1111",
        )
        app = _make_conflict_application()

        app.approve_application(confirm_existing_member=True)

        contacts = existing.emergency_contacts.order_by("id")
        assert contacts.count() == 1
        contact = contacts.first()
        assert contact.name == "Jane Doe"
        assert contact.relationship == "Spouse"
        assert contact.mobile_phone == "555-987-6543"

    def test_reuse_adds_second_contact_when_existing_is_a_different_person(self):
        existing = _make_existing_member()
        EmergencyContact.objects.create(
            member=existing,
            name="Old Contact",
            relationship="Kin",
            mobile_phone="555-111-1111",
        )
        app = _make_conflict_application()

        app.approve_application(confirm_existing_member=True)

        contacts = list(existing.emergency_contacts.order_by("id"))
        assert len(contacts) == 2
        # The unrelated row is untouched...
        old = contacts[0]
        assert old.name == "Old Contact"
        assert old.relationship == "Kin"
        assert old.mobile_phone == "555-111-1111"
        # ...and the application's contact is a new row, not an overwrite.
        new = contacts[1]
        assert new.name == "Jane Doe"
        assert new.relationship == "Spouse"
        assert new.mobile_phone == "555-987-6543"

    def test_reuse_is_idempotent(self):
        existing = _make_existing_member()
        app = _make_conflict_application()

        app.approve_application(confirm_existing_member=True)
        again = app.approve_application(confirm_existing_member=True)

        assert again.pk == existing.pk
        assert Member.objects.count() == 1

    def test_reuse_refuses_rejected_application(self):
        """Defense in depth: the reuse path must never flip a rejected
        application to approved, even if the caller passes a stale
        in-memory status."""
        existing = _make_existing_member()
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="rejected")
        app.refresh_from_db()

        with pytest.raises(ValueError, match="rejected"):
            app.approve_application(confirm_existing_member=True)

        existing.refresh_from_db()
        assert existing.is_active is False
        app.refresh_from_db()
        assert app.status == "rejected"
        assert app.member_account is None
        assert Member.objects.count() == 1

    def test_reuse_refuses_withdrawn_application(self):
        """The reuse path mirrors the create path: a withdrawn
        application must never be flipped to approved into an existing
        member account, even with a stale in-memory status (a review
        page open while the applicant withdraws)."""
        existing = _make_existing_member()
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="withdrawn")
        app.refresh_from_db()

        with pytest.raises(ValueError, match="withdrawn"):
            app.approve_application(confirm_existing_member=True)

        existing.refresh_from_db()
        assert existing.is_active is False
        app.refresh_from_db()
        assert app.status == "withdrawn"
        assert app.member_account is None
        assert Member.objects.count() == 1

    def test_create_path_refuses_withdrawn_application(self):
        """Defense in depth: the create-member path must never flip a
        withdrawn application to approved, even with a stale in-memory
        status (a review page open while the applicant withdraws)."""
        app = _make_conflict_application(ssa_member_number="5550001")
        MembershipApplication.objects.filter(pk=app.pk).update(status="withdrawn")
        app.refresh_from_db()
        members_before = Member.objects.count()

        with pytest.raises(ValueError, match="withdrawn"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "withdrawn"
        assert app.member_account is None
        assert Member.objects.count() == members_before

    def test_create_path_refuses_rejected_application(self):
        """The create-member path mirrors the reuse path: a closed
        (rejected) application cannot be resurrected by a stale review
        page."""
        app = _make_conflict_application(ssa_member_number="5550001")
        MembershipApplication.objects.filter(pk=app.pk).update(status="rejected")
        app.refresh_from_db()
        members_before = Member.objects.count()

        with pytest.raises(ValueError, match="rejected"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "rejected"
        assert app.member_account is None
        assert Member.objects.count() == members_before

    def test_create_path_refuses_email_held_by_member_without_ssa_match(self):
        """An application whose email belongs to an existing member WITHOUT
        a matching SSA number is unapprovable on the create path (member
        creation would fail in validate_email_available). It must fail with
        an actionable message instead of a raw email error, leaving the
        application pending for out-of-band resolution."""
        existing = _make_existing_member(
            email="john.doe1061@example.com", SSA_member_number="7777"
        )
        app = _make_conflict_application()  # SSA '1061' matches nobody
        members_before = Member.objects.count()

        with pytest.raises(ValueError, match="already registered"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.count() == members_before
        assert Member.objects.filter(pk=existing.pk).exists()

    def test_link_flag_false_when_row_already_linked_under_lock(self):
        """Concurrent/stale approval: the model must report that THIS call did
        not perform the link (its locked-row check early-returns), so the view
        does not schedule a duplicate account-setup email."""
        existing = _make_existing_member()
        app = _make_conflict_application()
        app.approve_application(confirm_existing_member=True)
        self.assertTrue(app._member_link_was_new)

        # Simulate a stale in-memory copy (hidden status field re-posted as
        # "pending") while the DB row is already approved and linked.
        stale = MembershipApplication.objects.get(pk=app.pk)
        stale.status = "pending"
        stale.member_account = None
        result = stale.approve_application(confirm_existing_member=True)

        self.assertEqual(result.pk, existing.pk)
        self.assertFalse(stale._member_link_was_new)

    def test_link_flag_true_when_new_member_created(self):
        app = _make_conflict_application(ssa_member_number="5550001")
        app.approve_application()
        self.assertTrue(app._member_link_was_new)

    def test_create_path_applies_concurrent_edit_committed_after_load(self):
        """A correction committed after this instance was loaded must win.

        Another reviewer edited the phone/address (SSA unchanged) while this
        review page was open; approving from the stale instance must apply
        the persisted values to the member, not overwrite them with the
        stale in-memory copy (#1061 review)."""
        app = _make_conflict_application(ssa_member_number="9998")
        stale = MembershipApplication.objects.get(pk=app.pk)
        MembershipApplication.objects.filter(pk=app.pk).update(
            phone="555-010-9999", address_line1="9 Edited Way", city="Editville"
        )

        member = stale.approve_application()

        member.refresh_from_db()
        assert member.phone == "555-010-9999"
        assert member.address == "9 Edited Way"
        assert member.city == "Editville"

    def test_create_path_refuses_concurrent_edit_blanking_required_field(self):
        """Validation runs against the refreshed state, not the pre-lock one.

        An edit that blanks a required field after this instance was loaded
        makes the application unapprovable: approval must refuse instead of
        applying a member record with a blank required contact field
        (#1061 review)."""
        app = _make_conflict_application(ssa_member_number="9997")
        stale = MembershipApplication.objects.get(pk=app.pk)
        MembershipApplication.objects.filter(pk=app.pk).update(phone="")
        members_before = Member.objects.count()

        with pytest.raises(ValueError, match="cannot be approved"):
            stale.approve_application()

        stale.refresh_from_db()
        assert stale.status == "pending"
        assert stale.member_account is None
        assert Member.objects.count() == members_before

    def test_reuse_path_applies_concurrent_edit_committed_after_load(self):
        """The reuse path reads the same in-memory instance for its SSA
        matching and member updates, so a concurrent contact edit must win
        there too (#1061 review)."""
        _make_existing_member()
        app = _make_conflict_application()
        stale = MembershipApplication.objects.get(pk=app.pk)
        MembershipApplication.objects.filter(pk=app.pk).update(phone="555-010-8888")

        member = stale.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.phone == "555-010-8888"

    def test_race_backstop_on_ssa_write_raises_conflict(self):
        """An SSA number committed after the pre-check surfaces SSAMemberConflict.

        Simulates the race the save-site backstop covers: the pre-check misses
        the row, another member takes the SSA number, and the real database
        unique constraint fires on the post-create save.
        """
        existing = _make_existing_member()
        app = _make_conflict_application()

        real_find = find_member_by_ssa_number
        calls = {"count": 0}

        def flaky_find(number):
            calls["count"] += 1
            if calls["count"] == 1:
                return None  # race: the pre-check misses the conflicting row
            return real_find(number)

        with patch(
            "members.models_applications.find_member_by_ssa_number",
            side_effect=flaky_find,
        ):
            with pytest.raises(SSAMemberConflict) as exc_info:
                app.approve_application()

        assert calls["count"] == 2  # pre-check + conflict-recovery lookup
        assert exc_info.value.member.pk == existing.pk
        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.filter(SSA_member_number="1061").count() == 1

    def test_reuse_adopts_application_email_when_unclaimed(self):
        _make_existing_member()
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.email == "john.doe1061@example.com"
        assert app._member_email_conflict is False

    def test_reuse_keeps_member_email_when_application_email_is_taken(self):
        _make_existing_member()
        Member.objects.create_user(
            username="squatter1061", email="john.doe1061@example.com"
        )
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.email == "hist.doe@example.com"
        assert app._member_email_conflict is True

    def test_reuse_retains_active_status_of_current_member(self):
        existing = _make_existing_member(membership_status="Full Member")
        assert existing.is_active is True
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        # An already-active member keeps their status and active flag rather
        # than being downgraded to the configured new-member status.
        assert member.is_active is True
        assert member.membership_status == "Full Member"

    def test_duplicate_nonblank_ssa_number_violates_database_constraint(self):
        # The CI-normalized unique constraint mirrors the approval pre-check:
        # whitespace/case variants of the same number cannot coexist.
        _make_existing_member()

        with pytest.raises(IntegrityError), transaction.atomic():
            Member.objects.create_user(
                username="dup.ssa1061",
                email="dup.ssa1061@example.com",
                SSA_member_number=" 1061 ",
            )

    def test_reuse_holds_email_for_protected_identity(self):
        # A staff/club-officer account keeps its own email address unless a
        # superuser reviews the change: the identity-edit policy must apply
        # to the reuse path too, not just direct profile edits (#1061 review).
        _make_existing_member(towpilot=True)
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.email == "hist.doe@example.com"
        assert app._member_email_protected_hold is True
        assert app._member_email_conflict is False

    def test_reuse_adopts_email_for_protected_identity_with_superuser(self):
        # A superuser reviewer is explicitly allowed to change a protected
        # identity's email.
        _make_existing_member(towpilot=True)
        reviewer = Member.objects.create_user(
            username="root1061",
            email="root1061@example.com",
            password="old-password-hash",
            is_superuser=True,
            membership_status="Full Member",
        )
        app = _make_conflict_application()

        member = app.approve_application(
            reviewed_by=reviewer, confirm_existing_member=True
        )

        member.refresh_from_db()
        assert member.email == "john.doe1061@example.com"
        assert app._member_email_protected_hold is False

    def test_reuse_rejects_stale_confirmed_member_id(self):
        # A stale confirmation id (the match changed after the review page
        # rendered) must fail closed even though the SSA number still
        # matches the stored record (#1061 review).
        existing = _make_existing_member()
        other = Member.objects.create_user(
            username="other1061", email="other1061@example.com"
        )
        app = _make_conflict_application()

        with pytest.raises(ValueError) as exc_info:
            app.approve_application(
                confirm_existing_member=True, confirmed_member_id=other.pk
            )

        assert "no longer matches" in str(exc_info.value)
        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        existing.refresh_from_db()
        assert existing.is_active is False
        assert Member.objects.count() == 2

    def test_reuse_reraises_when_ssa_match_changes_under_lock(self):
        # Between the pre-check and the under-lock re-verification another
        # transaction may repoint the conflict; the re-check must notice and
        # abort instead of editing the wrong member (#1061 review).
        existing = _make_existing_member()
        other = Member.objects.create_user(
            username="other1061", email="other1061@example.com"
        )
        app = _make_conflict_application()

        # The pre-check finds the real match so the approval routes into the
        # reuse path; the under-lock re-verification then sees a different
        # member and must abort (#1061 review).
        with patch(
            "members.models_applications.find_member_by_ssa_number",
            side_effect=[existing, other],
        ) as mocked_find:
            with pytest.raises(ValueError) as exc_info:
                app.approve_application(confirm_existing_member=True)

        assert "changed while the approval was in progress" in str(exc_info.value)
        assert mocked_find.call_count == 2  # pre-check + under-lock recheck
        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None

    def _grant_status_with_roles(self, status_name="Historian Status"):
        """A membership status whose activation grants a non-club role group."""
        from members.models import RoleMetadata
        from siteconfig.models import MembershipStatus, MembershipStatusRoleMapping

        status = MembershipStatus.objects.create(name=status_name, is_active=True)
        group = Group.objects.create(name=f"{status_name} Group")
        RoleMetadata.objects.create(
            group=group, key=f"{status_name}_key", display_name=status_name
        )
        MembershipStatusRoleMapping.objects.create(
            membership_status=status, role=group, enabled=True
        )
        return status

    def _configure_new_member_status(self, status_name):
        from siteconfig.models import SiteConfiguration

        # Replace whatever setUp configured: resolve_new_member_status() reads
        # SiteConfiguration.objects.first(), so two configs would make the
        # tests depend on row order.
        SiteConfiguration.objects.all().delete()
        # Set via queryset .update() on purpose: the tests below model a
        # configured status that was DEACTIVATED after the config was saved,
        # and SiteConfiguration.save()'s full_clean() would (correctly) refuse
        # to persist such a configuration directly.
        config = SiteConfiguration.objects.create(
            club_name="Historian Club",
            club_abbreviation="HC",
            domain_name="historian.org",
        )
        SiteConfiguration.objects.filter(pk=config.pk).update(
            new_member_status=status_name
        )

    def test_create_refuses_default_status_that_grants_roles(self):
        # The configured new-member status is validated even on the create
        # path: a non-superuser approval must not grant role-bearing status
        # just because there is no existing member to reuse (#1061 review).
        self._grant_status_with_roles()
        self._configure_new_member_status("Historian Status")
        app = _make_conflict_application(ssa_member_number="9999")
        members_before = Member.objects.count()

        with pytest.raises(ValidationError) as exc_info:
            app.approve_application()

        assert "grants roles" in str(exc_info.value)
        app.refresh_from_db()
        assert app.status == "pending"
        assert Member.objects.count() == members_before

    def test_reuse_refuses_role_granting_new_member_status(self):
        # Relinking onto a role-granting configured status is refused for the
        # same reason the create path refuses it: implicitly assigning the
        # status would implicitly grant its mapped roles.  The refusal is
        # configuration-driven, so even a reviewer who can manage members is
        # stopped — roles must be granted explicitly by a superuser (#1061
        # review).
        from django.contrib.auth.models import Permission

        self._grant_status_with_roles()
        self._configure_new_member_status("Historian Status")
        reviewer = _make_existing_member(
            username="reviewer1061",
            email="reviewer1061@example.com",
            SSA_member_number="2061",
            membership_status="Full Member",
            member_manager=True,
        )
        reviewer._sync_groups()
        reviewer.user_permissions.add(
            Permission.objects.get(
                codename="change_member", content_type__app_label="members"
            )
        )
        target = _make_existing_member()
        app = _make_conflict_application()

        with pytest.raises(ValidationError) as exc_info:
            app.approve_application(reviewed_by=reviewer, confirm_existing_member=True)

        assert "grants roles" in str(exc_info.value)
        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        target.refresh_from_db()
        assert target.is_active is False

    def test_find_by_normalized_ssa_matches_padded_values_and_excludes(self):
        # The under-lock re-verification mirrors the database constraint's
        # normalization, so padded legacy rows still match (#1061 review).
        member = _make_existing_member()
        Member.objects.filter(pk=member.pk).update(SSA_member_number=" AbC-1061 ")

        found = Member.find_by_normalized_ssa("abc-1061")
        assert found is not None
        assert found.pk == member.pk
        assert Member.find_by_normalized_ssa("abc-1061", exclude_pk=member.pk) is None
        assert Member.find_by_normalized_ssa("  ") is None
        assert Member.find_by_normalized_ssa(None) is None

    def test_reuse_preserves_address_continuation_when_street_matches(self):
        # A continuation line (unit/building) belongs to the SAME street:
        # relinking must not drop it (#1061 review).
        existing = _make_existing_member()
        Member.objects.filter(pk=existing.pk).update(
            address="123 Main St\nUnit 4\nBuilding C"
        )
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.address == "123 Main St\nUnit 4\nBuilding C"

    def test_reuse_drops_address_continuation_when_street_changed(self):
        # A continuation line from a DIFFERENT street must not be appended
        # to the new address — that would mail paperwork to the wrong unit
        # (#1061 review).
        existing = _make_existing_member()
        Member.objects.filter(pk=existing.pk).update(address="123 Main St\nUnit 4")
        app = _make_conflict_application(address_line1="456 New St")

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.address == "456 New St"

    def test_reuse_keeps_unmapped_country_as_last_address_line(self):
        # When the application's country does not map to a member country,
        # it is appended as the final address line — after any preserved
        # continuation lines (#1061 review).
        existing = _make_existing_member()
        Member.objects.filter(pk=existing.pk).update(address="123 Main St\nUnit 4")
        app = _make_conflict_application(country="Nowhere")

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.address == "123 Main St\nUnit 4\nNowhere"

    def test_reuse_into_active_member_ignores_invalid_new_member_status(self):
        # An already-active reused member keeps their status: validating
        # the club's new-member setting here would wrongly block unrelated
        # approvals (#1061 review).
        from siteconfig.models import MembershipStatus

        MembershipStatus.objects.create(name="Broken Status", is_active=False)
        self._configure_new_member_status("Broken Status")
        existing = _make_existing_member(membership_status="Full Member")
        assert existing.is_active is True
        app = _make_conflict_application()

        member = app.approve_application(confirm_existing_member=True)

        member.refresh_from_db()
        assert member.is_active is True
        assert member.membership_status == "Full Member"

    def test_create_refuses_inactive_configured_new_member_status(self):
        # The new-member setting is only consulted for members an approval
        # creates; an inactive configured status must fail the create path
        # before anything is written (#1061 review).
        from siteconfig.models import MembershipStatus

        MembershipStatus.objects.create(name="Broken Status", is_active=False)
        self._configure_new_member_status("Broken Status")
        app = _make_conflict_application(ssa_member_number="9999")

        with pytest.raises(ValueError) as exc_info:
            app.approve_application()

        assert "not an ACTIVE membership status" in str(exc_info.value)
        app.refresh_from_db()
        assert app.status == "pending"
        assert Member.objects.count() == 0

    def test_create_fails_closed_when_no_new_member_status_configured(self):
        # A blank setting must fail closed instead of guessing an initial
        # status from display order (#1061 review round 2).
        self._configure_new_member_status("")
        app = _make_conflict_application()

        with pytest.raises(ValueError, match="No new-member status is configured"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.count() == 0

    def test_create_refuses_when_every_status_in_the_table_is_inactive(self):
        # The DEFAULT_ACTIVE_STATUSES fallback must not rescue a populated
        # table whose statuses were all deactivated afterwards: validation
        # reads the database directly and fails closed (#1061 review round 2).
        from siteconfig.models import MembershipStatus

        # setUp configured "Probationary Member"; a queryset update bypasses
        # MembershipStatus.clean() on purpose.
        MembershipStatus.objects.update(is_active=False)
        app = _make_conflict_application()

        with pytest.raises(ValueError, match="not an ACTIVE membership status"):
            app.approve_application()

        app.refresh_from_db()
        assert app.status == "pending"
        assert Member.objects.count() == 0

    def test_reuse_refuses_when_confirmed_member_vanishes_before_approval(self):
        # The confirmation names the member shown in the comparison: if that
        # record is deleted between page render and submit, approval must not
        # silently reuse whatever match remains (#1061 review round 2).
        existing = _make_existing_member()
        app = _make_conflict_application()
        confirmed_pk = existing.pk

        with pytest.raises(SSAMemberConflict):
            app.approve_application()

        existing.delete()

        with pytest.raises(ValueError, match="no longer matches"):
            app.approve_application(
                confirm_existing_member=True,
                confirmed_member_id=str(confirmed_pk),
            )

        app.refresh_from_db()
        assert app.status == "pending"
        assert app.member_account is None
        assert Member.objects.count() == 0

    def test_reuse_clears_member_country_when_application_country_is_unmapped(self):
        # Skip-blank reuse still clears a stale country code when the
        # application's country is non-blank but unmapped (#1061 review
        # round 2): "OTHER" maps to no member country, and leaving "GB"
        # in place would misroute the member's address.
        existing = _make_existing_member(country="GB")
        app = _make_conflict_application(country="OTHER")

        with pytest.raises(SSAMemberConflict):
            app.approve_application()

        member = app.approve_application(confirm_existing_member=True)

        assert member.pk == existing.pk
        member.refresh_from_db()
        assert member.country == ""


class SSAConflictViewTests(TestCase):
    """Review-page conflict handling: comparison panel, gated reuse, emails."""

    def setUp(self):
        self.client = Client()

        from siteconfig.models import SiteConfiguration

        if not SiteConfiguration.objects.exists():
            SiteConfiguration.objects.create(
                club_name="Test Club",
                club_abbreviation="TC",
                domain_name="testclub.com",
                membership_application_enabled=True,
                new_member_status="Probationary Member",
            )

    def _login(self, **role):
        role.setdefault("membership_status", "Full Member")
        username = role.pop("username", "manager1061")
        user = Member.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="testpass",
            **role,
        )
        # TestCase delays on_commit callbacks until the outer transaction
        # exits; activate seeded role groups before using this fixture.
        if role.get("member_manager") or role.get("director"):
            user._sync_groups()
        self.client.force_login(user)
        return user

    def _detail_url(self, app):
        return reverse(
            "members:membership_application_detail", args=[app.application_id]
        )

    def test_detail_shows_comparison_panel_to_member_manager(self):
        self._login(member_manager=True)
        existing = _make_existing_member()
        app = _make_conflict_application()

        response = self.client.get(self._detail_url(app))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, existing.get_full_name())
        self.assertContains(response, f"Member #{existing.pk}")
        self.assertContains(response, "Approve as Existing Member")
        self.assertContains(response, "I have verified this is the same person")

    def test_director_sees_conflict_panel_read_only(self):
        self._login(username="director1061", director=True)
        existing = _make_existing_member()
        app = _make_conflict_application()

        response = self.client.get(self._detail_url(app))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, existing.get_full_name())

    def _login_with_hidden_contact_member(self, **role):
        viewer = self._login(**role)
        existing = _make_existing_member(
            contact_visibility={"email": "hide", "phone": "hide", "address": "hide"}
        )
        # Third-party emergency-contact data of the existing member: gated on
        # the same "phone" visibility rule as the member's own phones.
        EmergencyContact.objects.create(
            member=existing,
            name="Regina Contact",
            relationship="Sister",
            home_phone="555-111-2222",
        )
        app = _make_conflict_application()
        return viewer, existing, app

    def test_comparison_panel_masks_hidden_contact_fields_for_unprivileged_viewer(self):
        # Directors can review applications but do not hold the privileged
        # contact permission: the panel must honor the member's visibility,
        # including for the existing member's emergency contacts (#1061).
        _viewer, existing, app = self._login_with_hidden_contact_member(
            username="director1061", director=True
        )

        response = self.client.get(self._detail_url(app))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, existing.get_full_name())
        self.assertNotContains(response, existing.email)
        self.assertNotContains(response, existing.phone)
        ec = existing.emergency_contacts.get()
        self.assertNotContains(response, ec.name)
        self.assertNotContains(response, ec.home_phone)
        self.assertContains(response, "hidden (contact visibility)")

    def test_comparison_panel_shows_hidden_contact_fields_for_privileged_viewer(self):
        # Member managers hold members.view_privileged_contact and still see
        # the full comparison they need to confirm the match. Role flags sync
        # groups on commit, so grant the group membership explicitly (as the
        # contact-visibility tests do) to make the viewer privileged in-test.
        viewer, existing, app = self._login_with_hidden_contact_member(
            member_manager=True
        )
        viewer.groups.add(Group.objects.get(name="Member Managers"))

        response = self.client.get(self._detail_url(app))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, existing.email)
        self.assertContains(response, existing.phone)
        # The visibility gate must not hide emergency contacts from a
        # privileged viewer — they need them to confirm the match.
        ec = existing.emergency_contacts.get()
        self.assertContains(response, ec.name)
        self.assertContains(response, ec.home_phone)

    def test_approve_existing_member_requires_confirmation(self):
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()
        members_before = Member.objects.count()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve_existing_member",
                "admin_notes": "",
                "ssa_member_number": "1061",
                # confirm_same_person deliberately omitted
            },
        )

        self.assertEqual(response.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        self.assertEqual(Member.objects.count(), members_before)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_approve_existing_member_reuses_record_and_emails_once(self):
        self._login(member_manager=True)
        existing = _make_existing_member()
        app = _make_conflict_application()
        post_data = {
            "review_action": "approve_existing_member",
            "admin_notes": "",
            "ssa_member_number": "1061",
            "confirm_same_person": "on",
            "confirmed_member_id": str(existing.pk),
        }
        members_before = Member.objects.count()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self._detail_url(app), post_data)

        self.assertEqual(response.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, existing.pk)
        self.assertEqual(Member.objects.count(), members_before)
        # The applicant's email is adopted (it was unclaimed), so the setup
        # email goes to the new address, not the stale historical one.
        existing.refresh_from_db()
        self.assertEqual(existing.email, "john.doe1061@example.com")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["john.doe1061@example.com"])

        # A repeated approval sends no second email.
        with self.captureOnCommitCallbacks(execute=True):
            repeat = self.client.post(self._detail_url(app), post_data)
        self.assertEqual(repeat.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

    def test_stale_post_without_ssa_key_restores_stored_number(self):
        # An old review page whose form predates the SSA field posts without
        # the key; the stored number must survive and still raise the conflict
        # rather than being blanked and silently creating a duplicate.
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve",
                "admin_notes": "",
                # "ssa_member_number" deliberately absent (stale form)
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "1061")
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Cannot approve", text)

    def test_reuse_rejected_when_confirmed_member_no_longer_matches(self):
        # The confirmation is tied to the member shown in the comparison: if
        # the match changed after the page was rendered, nothing is changed.
        self._login(member_manager=True)
        existing = _make_existing_member()
        other = Member.objects.create_user(
            username="other1061", email="other1061@example.com"
        )
        app = _make_conflict_application()
        members_before = Member.objects.count()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve_existing_member",
                "admin_notes": "",
                "ssa_member_number": "1061",
                "confirm_same_person": "on",
                "confirmed_member_id": str(other.pk),
            },
        )

        self.assertEqual(response.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        existing.refresh_from_db()
        self.assertFalse(existing.is_active)
        self.assertEqual(Member.objects.count(), members_before)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_reuse_warns_and_keeps_email_when_application_email_taken(self):
        self._login(member_manager=True)
        existing = _make_existing_member()
        Member.objects.create_user(
            username="squatter1061", email="john.doe1061@example.com"
        )
        app = _make_conflict_application()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._detail_url(app),
                {
                    "review_action": "approve_existing_member",
                    "admin_notes": "",
                    "ssa_member_number": "1061",
                    "confirm_same_person": "on",
                    "confirmed_member_id": str(existing.pk),
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        existing.refresh_from_db()
        self.assertEqual(existing.email, "hist.doe@example.com")
        # No setup email: the application's address belongs to another
        # account, so the reused member kept their own address and the
        # setup link would go to the wrong person (#1061 review). The
        # reviewer is told so instead.
        self.assertEqual(len(mail.outbox), 0)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("already used by another member account", text)
        self.assertIn("no account setup email", text)

    def test_plain_approve_with_conflict_shows_actionable_message(self):
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve",
                "admin_notes": "",
                "ssa_member_number": "1061",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Cannot approve", text)
        self.assertNotIn("UNIQUE constraint failed", text)

    def test_save_corrections_updates_number_and_clears_conflict(self):
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_corrections",
                "admin_notes": "Wrong SSA number on file",
                "ssa_member_number": "9999",
                # The review page posts a render-time snapshot of the stored
                # value; matching it marks this correction as intentional.
                "ssa_member_number_snapshot": "1061",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Wrong SSA number on file")
        self.assertEqual(app.status, "pending")
        self.assertIsNone(response.context["ssa_conflict_member"])

    def test_save_corrections_refused_for_reviewed_application(self):
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(
            status="approved", admin_notes="Keep me"
        )
        app.refresh_from_db()

        self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_corrections",
                "admin_notes": "Changed notes",
                "ssa_member_number": "1234",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Keep me")

    def test_save_notes_persists_ssa_correction(self):
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")

        self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "reviewer note",
                "ssa_member_number": "8888",
                # The review page posts a render-time snapshot of the stored
                # value; matching it marks this correction as intentional.
                "ssa_member_number_snapshot": "9999",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "8888")
        self.assertEqual(app.admin_notes, "reviewer note")
        self.assertEqual(app.status, "pending")

    def test_save_corrections_rejected_when_stale_page_claims_pending(self):
        # A stale review page posts the hidden status field with the value it
        # had when the page was rendered; the guard must consult the persisted
        # status, not the posted one.
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(
            status="approved", admin_notes="Keep me"
        )

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_corrections",
                "admin_notes": "Changed notes",
                "ssa_member_number": "1234",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Keep me")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Corrections cannot be saved", text)

    def test_save_notes_rejected_when_stale_page_claims_pending(self):
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(
            status="rejected", admin_notes="Keep me"
        )

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "Changed notes",
                "ssa_member_number": "1234",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "rejected")
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Keep me")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Notes cannot be saved", text)

    def test_save_corrections_refused_for_withdrawn_application(self):
        # A withdrawn application is as closed as an approved/rejected one:
        # it can never be approved again, so reviewer corrections (including
        # an SSA number) must not mutate it (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(
            status="withdrawn", admin_notes="Keep me"
        )

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_corrections",
                "admin_notes": "Changed notes",
                "ssa_member_number": "1234",
                # A stale page may still post the pre-withdrawal status.
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "withdrawn")
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Keep me")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Corrections cannot be saved", text)

    def test_save_notes_refused_for_withdrawn_application(self):
        # Same closed-application guard as save_corrections (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(
            status="withdrawn", admin_notes="Keep me"
        )

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "Changed notes",
                "ssa_member_number": "1234",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "withdrawn")
        self.assertEqual(app.ssa_member_number, "9999")
        self.assertEqual(app.admin_notes, "Keep me")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Notes cannot be saved", text)

    def test_waitlist_rejected_when_stale_page_claims_pending(self):
        # A stale review page must not flip an already-approved application
        # to waitlisted (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="approved")

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "waitlist",
                "admin_notes": "",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Cannot add to waiting list", text)

    def test_reject_rejected_when_stale_page_claims_pending(self):
        # A stale review page must not flip a withdrawn application to
        # rejected (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="withdrawn")

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "reject",
                "admin_notes": "",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "withdrawn")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Cannot reject", text)

    def test_need_info_rejected_when_stale_page_claims_pending(self):
        # A stale review page must not reopen an approved application for
        # more information (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="approved")

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "need_info",
                "admin_notes": "",
                "status": "pending",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("Cannot request additional information", text)

    def test_save_notes_stale_page_keeps_newer_ssa_correction(self):
        # A stale review page posts the SSA value it rendered with. When the
        # stored value was corrected after render, Save Notes must keep the
        # stored value instead of silently reverting the correction — and the
        # notes themselves must still save (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        # Simulate another reviewer correcting the number after this page
        # loaded: the stored value moves on while the page still shows the
        # old one (its snapshot matches the old value, not the stored one).
        MembershipApplication.objects.filter(pk=app.pk).update(ssa_member_number="5678")

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "reviewer note",
                "ssa_member_number": "9999",
                "ssa_member_number_snapshot": "9999",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "5678")
        self.assertEqual(app.admin_notes, "reviewer note")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("was corrected while this review page was open", text)

    def test_save_corrections_stale_page_keeps_newer_ssa_correction(self):
        # Same stale-page protection for the corrections form: a correction
        # saved by another reviewer must not be reverted by a stale page's
        # Save Corrections (#1061 review).
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="9999")
        MembershipApplication.objects.filter(pk=app.pk).update(ssa_member_number="5678")

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_corrections",
                "admin_notes": "Wrong SSA number on file",
                "ssa_member_number": "9999",
                "ssa_member_number_snapshot": "9999",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "5678")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("was corrected while this review page was open", text)

    def test_failed_approve_rerender_keeps_snapshot_on_submitted_value(self):
        # An error re-render refreshes the application row, but the bound SSA
        # input still holds the reviewer's submitted value. The hidden
        # snapshot must stay on the value the input was rendered with (the
        # failed POST's snapshot), not jump to the refreshed stored value —
        # otherwise a Save Notes from the re-rendered page pairs stale input
        # with a fresh snapshot and silently reverts the correction (#1061
        # review).
        self._login(member_manager=True)
        app = _make_conflict_application(ssa_member_number="1061")
        # Another reviewer corrects the number after this page loaded.
        MembershipApplication.objects.filter(pk=app.pk).update(ssa_member_number="5678")

        # A failed Approve (the stale posted value trips the guard) re-renders
        # the review page with the bound input still showing "1061". The page
        # this POST came from rendered the snapshot before the correction, so
        # it carries "1061" — exactly what a browser would post back.
        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve",
                "admin_notes": "",
                "ssa_member_number": "1061",
                "ssa_member_number_snapshot": "1061",
            },
            follow=True,
        )
        self.assertContains(response, 'name="ssa_member_number_snapshot" value="1061"')

        # Save Notes from that re-rendered page posts input "1061" with
        # snapshot "1061": the guard must see the page as stale and keep the
        # stored correction instead of reverting it.
        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "reviewer note",
                "ssa_member_number": "1061",
                "ssa_member_number_snapshot": "1061",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "5678")
        self.assertEqual(app.admin_notes, "reviewer note")
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("was corrected while this review page was open", text)

    def test_conflict_rerender_refills_omitted_ssa_before_followup(self):
        # A legacy POST that omits ssa_member_number re-renders the page when
        # the approval hits a conflict. The re-render must refill the bound
        # input (and keep the hidden snapshot on the stored value) from the
        # refreshed application, NOT render a blank input: a blank would be
        # posted back by a follow-up Save Notes as an "intentional"
        # correction the staleness guard cannot catch (its snapshot matches
        # the stored value), erasing the stored number and letting a later
        # approval create a duplicate member (#1061 review).
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()

        # Legacy review page: posts the approve action WITHOUT the
        # ssa_member_number key (and without the snapshot field).
        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve",
                "admin_notes": "",
                "status": "pending",
            },
            follow=True,
        )

        # The conflict re-render refills the bound input and the hidden
        # snapshot with the stored number.
        self.assertContains(response, 'name="ssa_member_number" value="1061"')
        self.assertContains(response, 'name="ssa_member_number_snapshot" value="1061"')

        # Save Notes from that re-rendered page posts exactly the refilled
        # pair; the stored number and the pending status must survive, and
        # the conflicting member record must stay the only holder of "1061".
        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "save_notes",
                "admin_notes": "reviewer note",
                "ssa_member_number": "1061",
                "ssa_member_number_snapshot": "1061",
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "1061")
        self.assertEqual(app.admin_notes, "reviewer note")
        self.assertEqual(app.status, "pending")
        self.assertEqual(Member.objects.filter(SSA_member_number="1061").count(), 1)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_approve_existing_member_stale_tab_sends_no_second_email(self):
        # The account_already_exists check must use the persisted status: a
        # stale tab on an already-approved application must not re-send the
        # account-setup email.
        self._login(member_manager=True)
        existing = _make_existing_member()
        app = _make_conflict_application()
        app.status = "approved"
        app.member_account = existing
        app.save(update_fields=["status", "member_account"])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._detail_url(app),
                {
                    "review_action": "approve_existing_member",
                    "admin_notes": "",
                    "ssa_member_number": "1061",
                    "confirm_same_person": "on",
                    "status": "pending",
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, existing.pk)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("already approved", text)

    def test_approve_existing_member_refused_when_rejected(self):
        # Stale page: the hidden status field still says "pending", but the
        # application was rejected in the meantime. The reuse action must not
        # overturn the rejection.
        self._login(member_manager=True)
        existing = _make_existing_member()
        app = _make_conflict_application()
        MembershipApplication.objects.filter(pk=app.pk).update(status="rejected")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._detail_url(app),
                {
                    "review_action": "approve_existing_member",
                    "admin_notes": "",
                    "ssa_member_number": "1061",
                    "confirm_same_person": "on",
                    "status": "pending",
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        app.refresh_from_db()
        self.assertEqual(app.status, "rejected")
        self.assertIsNone(app.member_account)
        existing.refresh_from_db()
        self.assertFalse(existing.is_active)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("already been rejected", text)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_approve_existing_member_without_conflict_creates_account(self):
        self._login(member_manager=True)
        # The button is only offered while a conflict exists; if the number was
        # corrected away, approval falls through to creating a new member and
        # must not claim an existing record's history was preserved.
        app = _make_conflict_application(ssa_member_number="7777")
        members_before = Member.objects.count()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._detail_url(app),
                {
                    "review_action": "approve_existing_member",
                    "admin_notes": "",
                    "ssa_member_number": "7777",
                    "confirm_same_person": "on",
                },
                follow=True,
            )

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id is not None, True)
        self.assertEqual(Member.objects.count(), members_before + 1)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("No member record with that SSA number", text)
        self.assertNotIn("history are preserved", text)

    def test_public_status_page_does_not_leak_conflict_data(self):
        existing = _make_existing_member()
        app = _make_conflict_application()

        response = self.client.get(
            reverse("members:membership_application_status", args=[app.application_id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, existing.get_full_name())
        self.assertNotContains(response, existing.email)
        self.assertNotContains(response, "Approve as Existing Member")

    @override_settings(EMAIL_DEV_MODE=False)
    def test_reuse_warns_when_protected_member_email_held(self):
        # A protected account (staff/club officer) keeps its own email; the
        # reviewer sees a warning, and no setup email is sent to the stale
        # protected address (#1061 review).
        self._login(member_manager=True)
        existing = _make_existing_member(towpilot=True)
        app = _make_conflict_application()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self._detail_url(app),
                {
                    "review_action": "approve_existing_member",
                    "admin_notes": "",
                    "ssa_member_number": "1061",
                    "confirm_same_person": "on",
                    "confirmed_member_id": str(existing.pk),
                },
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, existing.pk)
        existing.refresh_from_db()
        self.assertEqual(existing.email, "hist.doe@example.com")
        self.assertEqual(len(mail.outbox), 0)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("protected account (staff or club officer)", text)
        self.assertIn("no account setup email", text)

    def test_conflict_error_rerender_clears_same_person_checkbox(self):
        # The confirmation checkbox must not survive an error re-render: if
        # the bound form comes back still carrying confirm_same_person, the
        # page would show the box checked for a comparison the reviewer
        # never confirmed (#1061 review round 2).
        self._login(member_manager=True)
        _make_existing_member()
        app = _make_conflict_application()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve",
                "admin_notes": "",
                "ssa_member_number": "1061",
                "confirm_same_person": "on",
            },
        )

        # The conflict path re-renders the review page in place.
        self.assertEqual(response.status_code, 200)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("already belongs", text)

        review_form = response.context["review_form"]
        self.assertTrue(review_form.is_bound)
        self.assertNotIn("confirm_same_person", review_form.data)

        html = response.content.decode()
        checkbox = re.search(r'<input[^>]*name="confirm_same_person"[^>]*>', html)
        if checkbox is None:
            self.fail("confirm_same_person checkbox not rendered")
        self.assertNotIn("checked", checkbox.group(0))

    def test_reuse_rejected_without_confirmed_member_id(self):
        # A submit missing confirmed_member_id (stale page, truncated form)
        # must not reuse whatever currently matches the SSA number: the
        # confirmation has to name the member that was compared (#1061
        # review round 2).
        self._login(member_manager=True)
        existing = _make_existing_member()
        app = _make_conflict_application()
        members_before = Member.objects.count()

        response = self.client.post(
            self._detail_url(app),
            {
                "review_action": "approve_existing_member",
                "admin_notes": "",
                "ssa_member_number": "1061",
                "confirm_same_person": "on",
                # "confirmed_member_id" deliberately absent
            },
            follow=True,
        )

        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        existing.refresh_from_db()
        self.assertEqual(existing.email, "hist.doe@example.com")
        self.assertFalse(existing.is_active)
        self.assertEqual(Member.objects.count(), members_before)
        current_match = find_member_by_ssa_number("1061")
        if current_match is None:
            self.fail("no member matches the SSA number after the rejection")
        self.assertEqual(current_match.pk, existing.pk)
        text = "\n".join(str(message) for message in response.context["messages"])
        self.assertIn("no longer the match", text)

    def test_conflict_panel_shows_full_display_name(self):
        # The comparison panel must show the member's full display name
        # (nickname/middle initial/suffix), not just first + last (#1061
        # review round 2).
        self._login(member_manager=True)
        existing = _make_existing_member(middle_initial="T")
        app = _make_conflict_application()

        response = self.client.get(self._detail_url(app))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, existing.full_display_name)


class ReconcileApplicationMemberCommandTests(TestCase):
    """The one-time #1061 incident reconciliation command."""

    def setUp(self):
        # _make_incident() approves an application, and approvals fail
        # closed without an explicit new-member status (#1061 review).
        _ensure_new_member_status_config()

    def _make_incident(self):
        """Recreate the incident: approved application linked to a duplicate."""
        keep = _make_existing_member()  # historical record with the SSA number
        # The coordinator removed the SSA number from the application and
        # re-approved, creating a duplicate member for the same person.
        app = _make_conflict_application(ssa_member_number="")
        duplicate = app.approve_application()
        self.assertEqual(app.member_account_id, duplicate.pk)
        return app, keep, duplicate

    def _run(self, app, keep, duplicate, **options):
        out = io.StringIO()
        call_command(
            "reconcile_application_member",
            application_id=app.application_id,
            keep_member_id=keep.pk,
            retire_member_id=duplicate.pk,
            stdout=out,
            **options,
        )
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        app, keep, duplicate = self._make_incident()

        output = self._run(app, keep, duplicate)

        self.assertIn("Dry run", output)
        app.refresh_from_db()
        self.assertEqual(app.member_account_id, duplicate.pk)
        keep.refresh_from_db()
        self.assertFalse(keep.is_active)
        duplicate.refresh_from_db()
        self.assertEqual(duplicate.membership_status, resolve_new_member_status())

    def test_apply_relinks_and_retires_duplicate(self):
        app, keep, duplicate = self._make_incident()

        output = self._run(app, keep, duplicate, apply=True)

        self.assertIn("Applied", output)
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, keep.pk)
        self.assertIn("Reconciled", app.admin_notes or "")
        keep.refresh_from_db()
        self.assertTrue(keep.is_active)
        self.assertEqual(keep.membership_status, resolve_new_member_status())
        duplicate.refresh_from_db()
        self.assertFalse(duplicate.is_active)
        self.assertEqual(duplicate.membership_status, "Non-Member")

    def test_apply_twice_does_not_duplicate_audit_note(self):
        app, keep, duplicate = self._make_incident()

        self._run(app, keep, duplicate, apply=True)
        self._run(app, keep, duplicate, apply=True)

        app.refresh_from_db()
        self.assertEqual(app.member_account_id, keep.pk)
        self.assertEqual(
            (app.admin_notes or "").count("Reconciled SSA-conflict duplicate"),
            1,
        )
        keep.refresh_from_db()
        self.assertTrue(keep.is_active)
        duplicate.refresh_from_db()
        self.assertFalse(duplicate.is_active)

    def test_refuses_when_linked_to_another_member(self):
        app, keep, duplicate = self._make_incident()
        other = Member.objects.create_user(
            username="unrelated1061", email="unrelated1061@example.com"
        )
        MembershipApplication.objects.filter(pk=app.pk).update(member_account=other)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("neither", str(ctx.exception))

        # Nothing changed.
        app.refresh_from_db()
        self.assertEqual(app.member_account_id, other.pk)
        keep.refresh_from_db()
        self.assertFalse(keep.is_active)

    def test_invalid_arguments_raise_command_error(self):
        app, keep, duplicate = self._make_incident()

        # Unknown application.
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_application_member",
                application_id="00000000-0000-0000-0000-000000000000",
                keep_member_id=keep.pk,
                retire_member_id=duplicate.pk,
            )

        # Missing member.
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_application_member",
                application_id=app.application_id,
                keep_member_id=keep.pk,
                retire_member_id=999999,
            )

        # keep == retire.
        with self.assertRaises(CommandError):
            call_command(
                "reconcile_application_member",
                application_id=app.application_id,
                keep_member_id=keep.pk,
                retire_member_id=keep.pk,
            )

    def test_refuses_non_approved_application(self):
        app, keep, duplicate = self._make_incident()
        MembershipApplication.objects.filter(pk=app.pk).update(status="pending")

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("pending", str(ctx.exception))

        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(app.member_account_id, duplicate.pk)

    def test_apply_preserves_original_review_audit(self):
        from datetime import datetime, timezone

        app, keep, duplicate = self._make_incident()
        reviewer = Member.objects.create_user(
            username="reviewer1061", email="reviewer1061@example.com"
        )
        sentinel = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
        MembershipApplication.objects.filter(pk=app.pk).update(
            reviewed_by=reviewer, reviewed_at=sentinel
        )
        app.refresh_from_db()

        self._run(app, keep, duplicate, apply=True)

        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, keep.pk)
        self.assertEqual(app.reviewed_by_id, reviewer.pk)
        self.assertEqual(app.reviewed_at, sentinel)

    def test_retry_with_mistyped_retire_id_refuses_unrelated_member(self):
        # After a correct reconciliation, a mistyped --retire-member-id on a
        # retry must not deactivate an unrelated member: the application is
        # linked to the keep record, which matches neither role for the typo.
        app, keep, duplicate = self._make_incident()
        self._run(app, keep, duplicate, apply=True)

        typo = Member.objects.create_user(
            username="typo1061",
            email="typo1061@example.com",
            membership_status="Full Member",
        )
        with self.assertRaises(CommandError) as ctx:
            call_command(
                "reconcile_application_member",
                application_id=app.application_id,
                keep_member_id=keep.pk,
                retire_member_id=typo.pk,
                stdout=io.StringIO(),
            )
        self.assertIn("neither", str(ctx.exception))

        typo.refresh_from_db()
        self.assertTrue(typo.is_active)
        app.refresh_from_db()
        self.assertEqual(app.member_account_id, keep.pk)
        duplicate.refresh_from_db()
        self.assertFalse(duplicate.is_active)

    def test_apply_refuses_when_duplicate_has_blocking_activity(self):
        app, keep, duplicate = self._make_incident()
        # An application review is related activity outside the inert
        # allowlist; retiring the duplicate must not silently orphan it.
        MembershipApplication.objects.filter(pk=app.pk).update(reviewed_by=duplicate)

        dry = self._run(app, keep, duplicate)
        self.assertIn("related: MembershipApplication.reviewed_applications = 1", dry)
        self.assertIn("[blocks --apply]", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        app.refresh_from_db()
        self.assertEqual(app.member_account_id, duplicate.pk)
        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_dry_run_lists_related_object_counts(self):
        app, keep, duplicate = self._make_incident()

        output = self._run(app, keep, duplicate)

        # Counts enumerate Member._meta directly, so reverse relations are
        # listed with their model-qualified labels. The application being
        # reconciled is excluded from the duplicate's application count —
        # relinking it is the point of the command.
        self.assertIn("related: EmergencyContact.emergency_contacts = 1", output)
        self.assertNotIn("membership_applications", output)

        # A second application on the duplicate is real activity: counted,
        # and blocking --apply.
        import uuid

        second = MembershipApplication.objects.get(pk=app.pk)
        second.pk = None
        second.application_id = uuid.uuid4()
        second.status = "pending"
        second.save()

        output = self._run(app, keep, duplicate)
        self.assertIn(
            "related: MembershipApplication.membership_applications = 1", output
        )
        self.assertIn("[blocks --apply]", output)

    def test_forward_m2m_groups_are_counted_and_block_apply(self):
        from django.contrib.auth.models import Group

        app, keep, duplicate = self._make_incident()
        group, _created = Group.objects.get_or_create(name="Stats Mongers")
        duplicate.groups.add(group)

        dry = self._run(app, keep, duplicate)
        self.assertIn("related: Group.groups = 1", dry)
        self.assertIn("[blocks --apply]", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_refuses_unlinked_application(self):
        app, keep, duplicate = self._make_incident()
        MembershipApplication.objects.filter(pk=app.pk).update(member_account=None)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("not linked", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_apply_refuses_when_duplicate_has_account_state(self):
        from django.utils import timezone

        app, keep, duplicate = self._make_incident()
        # Credentials, login history, and elevated flags must be reviewed
        # before the duplicate is deactivated — silently retiring an account
        # someone has logged into is not this command's job.
        Member.objects.filter(pk=duplicate.pk).update(
            last_login=timezone.now(), is_staff=True
        )

        dry = self._run(app, keep, duplicate)
        self.assertIn("has logged in", dry)
        self.assertIn("has is_staff enabled", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))
        self.assertIn("account state", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_apply_refuses_when_emergency_contacts_differ(self):
        app, keep, duplicate = self._make_incident()
        # The duplicate accumulated a second emergency contact, and the
        # existing one carries a home phone the application never recorded.
        # The relink carries at most one contact; anything more would be
        # lost when the duplicate is deactivated.
        duplicate.emergency_contacts.create(
            name="Second Contact", relationship="Friend", mobile_phone="555-000-1111"
        )
        duplicate.emergency_contacts.update(home_phone="555-111-0000")

        dry = self._run(app, keep, duplicate)
        self.assertIn("holds 2 emergency contacts", dry)
        self.assertIn("home phone", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_apply_refuses_when_keep_has_protected_authority(self):
        app, keep, duplicate = self._make_incident()
        # The relink re-runs the approval, which refuses to modify protected
        # accounts; surface that in the plan instead of failing mid-apply.
        Member.objects.filter(pk=keep.pk).update(is_superuser=True)

        dry = self._run(app, keep, duplicate)
        self.assertIn("elevated privileges", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("keep member", str(ctx.exception))

        app.refresh_from_db()
        self.assertEqual(app.member_account_id, duplicate.pk)

    def test_apply_refuses_when_keep_is_disabled_with_active_status(self):
        app, keep, duplicate = self._make_incident()
        # An active status with is_active=False is an explicitly disabled
        # account; the relink must not reactivate it. Set via queryset
        # update so Member.save()'s is_active derivation does not "fix" it.
        Member.objects.filter(pk=keep.pk).update(
            membership_status=resolve_new_member_status()
        )
        keep.refresh_from_db()
        self.assertFalse(keep.is_active)

        dry = self._run(app, keep, duplicate)
        self.assertIn("disabled account", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("keep member", str(ctx.exception))

    def test_dry_run_flags_retire_profile_fields_missing_from_application(self):
        # The preflight must compare the retire record's profile against the
        # application, not just its contacts: fields present only on the
        # retire record would be lost when it is deactivated (#1061 review).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=duplicate.pk).update(phone="555-999-8888")

        dry = self._run(app, keep, duplicate)
        self.assertIn("retire record has '555-999-8888'", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        app.refresh_from_db()
        self.assertEqual(app.member_account_id, duplicate.pk)

    def test_dry_run_flags_retire_emergency_contact_detail_fields(self):
        # The contact-gap check covers address and preferred-contact-method
        # fields too, not only phone numbers (#1061 review).
        app, keep, duplicate = self._make_incident()
        duplicate.emergency_contacts.update(
            address="789 Oak Ave",
            preferred_contact_method="email",
            preferred_contact_details="jane@example.com",
        )

        dry = self._run(app, keep, duplicate)
        self.assertIn("an address", dry)
        self.assertIn("a preferred contact method", dry)
        self.assertIn("preferred contact details", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_apply_emails_setup_link_to_surviving_member_once(self):
        # After the relink the surviving member needs a fresh account-setup
        # link — the old one pointed at the retired duplicate's account
        # (#1061 review). A repeated (idempotent) run must not re-send it.
        app, keep, duplicate = self._make_incident()

        with self.captureOnCommitCallbacks(execute=True):
            output = self._run(app, keep, duplicate, apply=True)
        self.assertIn("Applied", output)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["john.doe1061@example.com"])

        # The second run is an allowed idempotent retry (the pair marker in
        # the audit note lets the preflight accept the relinked application)
        # and must leave the outbox untouched.
        with self.captureOnCommitCallbacks(execute=True):
            self._run(app, keep, duplicate, apply=True)
        self.assertEqual(len(mail.outbox), 1)

    def test_dry_run_flags_retire_certificate_missing_from_keep_and_app(self):
        # A certificate held only by the retire record would be lost when
        # the duplicate is deactivated: preflight must block the relink
        # until it is copied to the keep record (#1061 review round 2).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=duplicate.pk).update(
            pilot_certificate_number="GL-1234"
        )

        dry = self._run(app, keep, duplicate)
        self.assertIn("pilot certificate 'GL-1234'", dry)
        self.assertIn("retire member credentials", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_dry_run_flags_retire_glider_rating_missing_from_keep_and_app(self):
        # The same loss check covers the glider rating (#1061 review round 2).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=duplicate.pk).update(glider_rating="Silver C")

        dry = self._run(app, keep, duplicate)
        self.assertIn("glider rating 'Silver C'", dry)
        self.assertIn("retire member credentials", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_dry_run_does_not_flag_rating_the_relink_carries(self):
        # A keep record's "none" rating means "no rating on record", not a
        # credential to preserve: when the application carries the retire
        # record's actual rating, the relink adopts it (the model's reuse
        # rule), so nothing would be lost and no gap may be flagged (#1061
        # review).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=keep.pk).update(glider_rating="none")
        Member.objects.filter(pk=duplicate.pk).update(glider_rating="private")
        MembershipApplication.objects.filter(pk=app.pk).update(glider_rating="private")

        dry = self._run(app, keep, duplicate)
        self.assertNotIn("glider rating", dry)

        output = self._run(app, keep, duplicate, apply=True)
        self.assertIn("Applied", output)
        duplicate.refresh_from_db()
        self.assertFalse(duplicate.is_active)

    def test_dry_run_flags_retire_rating_the_relink_cannot_carry(self):
        # keep "none" + application "private": the relink adopts "private"
        # on the keep record, so the retire record's "commercial" would
        # still be lost — the gap must be flagged, now predicting the
        # corrected expected value (#1061 review).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=keep.pk).update(glider_rating="none")
        Member.objects.filter(pk=duplicate.pk).update(glider_rating="commercial")
        MembershipApplication.objects.filter(pk=app.pk).update(glider_rating="private")

        dry = self._run(app, keep, duplicate)
        self.assertIn("glider rating 'commercial'", dry)
        self.assertIn("'private' on the keep record", dry)

    def test_dry_run_flags_retire_only_value_the_relink_cannot_carry(self):
        # A value only the retire record has (application blank, keep
        # blank) would be lost at deactivation; preflight must flag it
        # instead of silently dropping it (#1061 review round 2).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=duplicate.pk).update(mobile_phone="555-333-4444")

        dry = self._run(app, keep, duplicate)
        self.assertIn("mobile_phone: retire record has '555-333-4444'", dry)
        self.assertIn("that the application does not record", dry)
        self.assertIn("retire member profile", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    @override_settings(EMAIL_DEV_MODE=False)
    def test_apply_retry_after_relink_tolerates_new_retire_only_drift(self):
        # Once the pair marker is in the audit note, a repeat run is an
        # allowed idempotent retry: retire-only drift added after the
        # first relink must not wedge it (#1061 review round 2).
        app, keep, duplicate = self._make_incident()

        with self.captureOnCommitCallbacks(execute=True):
            output = self._run(app, keep, duplicate, apply=True)
        self.assertIn("Applied", output)

        Member.objects.filter(pk=duplicate.pk).update(mobile_phone="555-333-4444")

        with self.captureOnCommitCallbacks(execute=True):
            retry = self._run(app, keep, duplicate, apply=True)
        self.assertIn("Applied", retry)

        duplicate.refresh_from_db()
        self.assertFalse(duplicate.is_active)
        app.refresh_from_db()
        self.assertEqual(app.member_account_id, keep.pk)

    def test_dry_run_flags_email_divergence_between_retire_and_application(self):
        # The relink only frees the application's address when the
        # duplicate still holds it; divergent addresses must be resolved
        # before the relink (#1061 review round 2).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=duplicate.pk).update(email="changed@example.com")

        dry = self._run(app, keep, duplicate)
        self.assertIn("retire record has 'changed@example.com'", dry)
        self.assertIn("the application has 'john.doe1061@example.com'", dry)
        self.assertIn("retire member email", dry)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        self.assertIn("Refusing to retire", str(ctx.exception))

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)

    def test_apply_rolls_back_when_relink_trips_protected_email_hold(self):
        # A club-role-only keep (towpilot) passes preflight but trips the
        # protected-email hold inside the relink; the command must roll
        # the whole transaction back — nothing freed, unlinked or retired
        # (#1061 review round 2).
        app, keep, duplicate = self._make_incident()
        Member.objects.filter(pk=keep.pk).update(towpilot=True)

        with self.assertRaises(CommandError) as ctx:
            self._run(app, keep, duplicate, apply=True)
        message = str(ctx.exception)
        self.assertIn("protected hold", message)
        self.assertIn("Rolled back", message)

        duplicate.refresh_from_db()
        self.assertTrue(duplicate.is_active)
        self.assertEqual(duplicate.email, "john.doe1061@example.com")
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        self.assertEqual(app.member_account_id, duplicate.pk)
        keep.refresh_from_db()
        self.assertEqual(keep.email, "hist.doe@example.com")
        self.assertEqual(len(mail.outbox), 0)
