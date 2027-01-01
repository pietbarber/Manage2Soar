"""Tests for issue #1227: application review completeness, US state mapping,
and digits-only SSA/FAA identifiers.

Covers:
- ``normalize_us_state`` units and the ``_apply_application_fields`` transfer fix
  (create path, legacy ``country="US"`` rows, non-US freeform, reuse path).
- Digits-only identifier validation on the application and review forms,
  including the conditional FAA requirement, the foreign-pilot exemption and
  action-scoped review validation.
- The detail page: every submitted answer visible to a membership manager,
  explicit-No/0 answers distinguished from blanks, read-only director view,
  403 for unprivileged users.
- The review workflow end to end: legacy FAA correction without an SSA
  conflict, clearing a required FAA, not-in-POST preservation, approval
  mismatch, snapshot staleness, administrative actions with invalid legacy
  identifiers, and stored-answer regressions.
- The ``approve_application()`` model backstop and leading-zero preservation.
- The ``normalize_member_states`` and ``audit_application_identifiers``
  management commands.
"""

import io
import re
import uuid
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from members.constants.locations import normalize_us_state
from members.forms_applications import (
    MembershipApplicationForm,
    MembershipApplicationReviewForm,
)
from members.models import Member
from members.models_applications import MembershipApplication
from siteconfig.models import SiteConfiguration


def _application_data(**overrides):
    """Valid, approvable application kwargs; unique email unless overridden."""
    data = dict(
        first_name="John",
        last_name="Doe",
        email=f"applicant-{uuid.uuid4().hex[:10]}@example.com",
        phone="555-123-4567",
        address_line1="123 Main St",
        city="Anytown",
        state="CA",
        zip_code="12345",
        country="USA",
        soaring_goals="Learn to soar",
        agrees_to_terms=True,
        agrees_to_safety_rules=True,
        agrees_to_financial_obligations=True,
        emergency_contact_name="Jane Doe",
        emergency_contact_relationship="Spouse",
        emergency_contact_phone="555-987-6543",
    )
    data.update(overrides)
    return data


def _ensure_new_member_status_config():
    """SiteConfiguration needed by approval (new_member_status lookup)."""
    if not SiteConfiguration.objects.exists():
        SiteConfiguration.objects.create(
            club_name="Test Club",
            club_abbreviation="TC",
            domain_name="testclub.com",
            new_member_status="Probationary Member",
            membership_application_enabled=True,
        )


# Module-level function: pytest.ini leaves python_classes at its default
# (Test*), so a plain class not named Test* would be silently uncollected.
@pytest.mark.parametrize(
    "value,expected",
    [
        ("MD", "MD"),
        ("md", "MD"),
        ("Maryland", "MD"),
        (" maryland ", "MD"),
        ("mARYLAND", "MD"),
        ("New  York", "NY"),
        ("District of Columbia", "DC"),
        # Collapsed inner whitespace must not manufacture a code.
        ("M D", None),
        ("", None),
        (None, None),
        ("   ", None),
        ("Ontario", None),
        ("Misspelaand", None),
        # PR/VI are deliberately absent from US_STATE_CHOICES.
        ("PR", None),
    ],
)
def test_normalize_us_state(value, expected):
    """Pure-function units for the shared state normalizer (issue #1227)."""
    assert normalize_us_state(value) == expected


@pytest.mark.django_db
class StateTransferTests(TestCase):
    """Approval transfers a resolvable US state into ``state_code``."""

    def setUp(self):
        _ensure_new_member_status_config()

    def test_spelled_out_state_becomes_code_on_create(self):
        app = MembershipApplication.objects.create(
            **_application_data(state="Maryland")
        )
        app.approve_application()
        member = app.member_account
        self.assertEqual(member.state_code, "MD")
        self.assertEqual(member.state_freeform, "")

    def test_code_and_whitespace_survive(self):
        app = MembershipApplication.objects.create(**_application_data(state=" MD "))
        app.approve_application()
        member = app.member_account
        self.assertEqual(member.state_code, "MD")
        self.assertEqual(member.state_freeform, "")

    def test_legacy_us_country_code_also_normalizes(self):
        # The transfer is gated on country in ("USA", "US"); only the state
        # fields are asserted here (member.country mapping for "US" is out of
        # scope for this issue).
        app = MembershipApplication.objects.create(
            **_application_data(country="US", state="Virginia")
        )
        app.approve_application()
        member = app.member_account
        self.assertEqual(member.state_code, "VA")
        self.assertEqual(member.state_freeform, "")

    def test_non_us_province_keeps_freeform(self):
        app = MembershipApplication.objects.create(
            **_application_data(country="CAN", state="Ontario")
        )
        app.approve_application()
        member = app.member_account
        self.assertEqual(member.state_code, "")
        self.assertEqual(member.state_freeform, "Ontario")

    def test_reuse_path_skips_blank_state_and_overwrites_resolvable_one(self):
        # Returning-member policy (unchanged by #1227): only blanks are
        # skipped; a resolvable non-empty state overwrites.
        member = Member.objects.create_user(
            username="reuse1227",
            email="reuse1227@example.com",
            password="testpass",
            state_code="VA",
        )
        blank = MembershipApplication.objects.create(**_application_data(state=""))
        blank._apply_application_fields(member, skip_blanks=True)
        self.assertEqual(member.state_code, "VA")

        moving = MembershipApplication.objects.create(
            **_application_data(state="Maryland")
        )
        moving._apply_application_fields(member, skip_blanks=True)
        self.assertEqual(member.state_code, "MD")
        self.assertEqual(member.state_freeform, "")


INVALID_IDENTIFIER_VALUES = [
    "I don't know",
    "PPL: 12345",
    "1 234",
    "+1",
    "1.5",
    "1e5",
    "abc",
    "１２３",  # full-width digits
    "١٢٣",  # Arabic-Indic digits
]


class ApplicationFormIdentifierTests(TestCase):
    """Digits-only validation on the public application form.

    Must subclass TestCase: pytest.ini leaves python_classes at its default
    (Test*), so a plain class here would be silently uncollected.
    """

    def _form(self, **overrides):
        return MembershipApplicationForm(data=_application_data(**overrides))

    def test_ssa_rejects_non_digits(self):
        for value in INVALID_IDENTIFIER_VALUES:
            with self.subTest(value=value):
                form = self._form(ssa_member_number=value)
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.errors["ssa_member_number"],
                    [
                        "Enter the SSA member number as digits only "
                        "(0-9), or leave it blank."
                    ],
                )

    def test_faa_rejects_non_digits(self):
        for value in INVALID_IDENTIFIER_VALUES:
            with self.subTest(value=value):
                form = self._form(pilot_certificate_number=value)
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.errors["pilot_certificate_number"],
                    [
                        "Enter the FAA pilot certificate number as digits "
                        "only (0-9), or leave it blank."
                    ],
                )

    def test_leading_zeros_are_accepted(self):
        form = self._form(ssa_member_number="00123", pilot_certificate_number="00456")
        self.assertTrue(form.is_valid(), form.errors)

    def test_blank_ssa_is_accepted(self):
        form = self._form(ssa_member_number="")
        self.assertTrue(form.is_valid(), form.errors)

    def test_faa_required_when_us_ratings_claimed(self):
        form = self._form(
            has_private_pilot=True,
            glider_rating="student",
            pilot_certificate_number="",
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["pilot_certificate_number"],
            [
                "Please provide your FAA pilot certificate number since you "
                "indicated you have US pilot ratings."
            ],
        )

    def test_foreign_pilot_exempt_from_faa_requirement(self):
        form = self._form(glider_rating="foreign", pilot_certificate_number="")
        self.assertTrue(form.is_valid(), form.errors)

    def test_invalid_faa_with_ratings_yields_only_digits_error(self):
        # The conditional "required" error must not double up with the
        # digits-only error on the same field.
        form = self._form(
            has_private_pilot=True,
            glider_rating="student",
            pilot_certificate_number="PPL: 9",
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["pilot_certificate_number"],
            [
                "Enter the FAA pilot certificate number as digits only "
                "(0-9), or leave it blank."
            ],
        )


class ReviewFormIdentifierTests(TestCase):
    """Action-scoped identifier validation on the review form.

    Must subclass TestCase: pytest.ini leaves python_classes at its default
    (Test*), so a plain class here would be silently uncollected.
    """

    def _form(self, app, data):
        return MembershipApplicationReviewForm(data=data, instance=app)

    def test_approve_rejects_invalid_stored_identifier(self):
        app = MembershipApplication.objects.create(
            **_application_data(pilot_certificate_number="PPL: 123")
        )
        form = self._form(
            app,
            {
                "review_action": "approve",
                "status": app.status,
                "pilot_certificate_number": "PPL: 123",
            },
        )
        self.assertFalse(form.is_valid())
        self.assertIn("digits only", form.errors["pilot_certificate_number"][0])

    def test_administrative_actions_pass_with_invalid_unchanged_identifier(self):
        # A legacy invalid number must not block actions whose purpose is
        # often to ask the applicant for the correct number.
        cases = [
            ("save_notes", {}),
            ("reject", {}),
            ("waitlist", {}),
            ("need_info", {"admin_notes": "Please send your FAA certificate number."}),
        ]
        for action, extra in cases:
            with self.subTest(action=action):
                app = MembershipApplication.objects.create(
                    **_application_data(pilot_certificate_number="PPL: 123")
                )
                data = {
                    "review_action": action,
                    "status": app.status,
                    "admin_notes": "",
                }
                data.update(extra)
                data["pilot_certificate_number"] = "PPL: 123"
                form = self._form(app, data)
                self.assertTrue(form.is_valid(), form.errors)

    def test_edited_invalid_identifier_is_refused_even_under_save_notes(self):
        app = MembershipApplication.objects.create(
            **_application_data(pilot_certificate_number="PPL: 123")
        )
        form = self._form(
            app,
            {
                "review_action": "save_notes",
                "status": app.status,
                "admin_notes": "",
                "pilot_certificate_number": "9999 bad",
            },
        )
        self.assertFalse(form.is_valid())
        self.assertIn("digits only", form.errors["pilot_certificate_number"][0])

    def test_missing_identifier_keys_are_skipped(self):
        # Older cached forms without the identifier fields must not fail
        # validation (the view restores stored values for absent keys).
        app = MembershipApplication.objects.create(
            **_application_data(pilot_certificate_number="PPL: 123")
        )
        form = self._form(app, {"review_action": "approve", "status": app.status})
        self.assertTrue(form.is_valid(), form.errors)

    def test_required_faa_cannot_be_cleared_under_save_corrections(self):
        app = MembershipApplication.objects.create(
            **_application_data(
                has_private_pilot=True,
                glider_rating="student",
                pilot_certificate_number="12345",
            )
        )
        form = self._form(
            app,
            {
                "review_action": "save_corrections",
                "status": app.status,
                "admin_notes": "",
                "pilot_certificate_number": "",
            },
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["pilot_certificate_number"],
            [
                "Please provide the FAA pilot certificate number since the "
                "applicant indicated US pilot ratings."
            ],
        )

    def test_foreign_pilot_exempt_on_review_form(self):
        app = MembershipApplication.objects.create(
            **_application_data(glider_rating="foreign", pilot_certificate_number="")
        )
        form = self._form(
            app,
            {
                "review_action": "save_corrections",
                "status": app.status,
                "admin_notes": "",
                "pilot_certificate_number": "",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)


def _row_pattern(label, value):
    """Match an info-row whose value starts with ``value``.

    The detail template renders values inline in the value div; some values
    are wrapped in ``<a>`` (mailto/tel links) or ``<p>`` (linebreaks filter).
    """
    return re.compile(
        re.escape(f">{label}:")
        + r'</div>\s*<div class="info-value">\s*(?:<p>|<a [^>]*>)?'
        + re.escape(str(value))
    )


class DetailPageTests(TestCase):
    """The review detail page shows every submitted answer (#1227 Scope A)."""

    def setUp(self):
        self.client = Client()
        _ensure_new_member_status_config()

    def _login(self, **role):
        role.setdefault("membership_status", "Full Member")
        username = role.pop("username", "manager1227")
        user = Member.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="testpass",
            **role,
        )
        # TestCase wraps each test in a transaction, so the role-sync
        # on_commit callback does not run before the request below.
        if role.get("member_manager") or role.get("director"):
            user._sync_groups()
        self.client.force_login(user)
        return user

    def _detail_url(self, app):
        return reverse(
            "members:membership_application_detail", args=[app.application_id]
        )

    def _content(self, app):
        response = self.client.get(self._detail_url(app))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_fully_populated_application_shows_every_answer(self):
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                first_name="Margaret",
                middle_initial="T",
                last_name="Higgins",
                name_suffix="Jr",
                email="margaret1227@example.com",
                phone="555-123-4567",
                mobile_phone="555-987-6543",
                address_line1="456 Soaring Ave",
                address_line2="Apt 7",
                city="Glidingville",
                state="Maryland",
                zip_code="21000",
                country="USA",
                emergency_contact_name="Otto Higgins",
                emergency_contact_relationship="Brother",
                emergency_contact_phone="555-222-3333",
                has_private_pilot=True,
                has_commercial_pilot=False,
                has_cfi=False,
                glider_rating="student",
                pilot_certificate_number="00456",
                ssa_member_number="00123",
                total_flight_hours=0,
                glider_flight_hours=10,
                recent_flight_hours=0,
                previous_club_memberships="Sky Club",
                previous_member_at_this_club=True,
                insurance_rejection_history=False,
                club_rejection_history=True,
                club_rejection_details="Weather closed the club",
                aviation_incidents=False,
                soaring_goals="Learn to thermal",
                availability="Weekends",
                additional_comments="Looking forward to it",
            )
        )
        content = self._content(app)
        rows = [
            ("Name", "Margaret T. Higgins Jr"),
            ("Email", "margaret1227@example.com"),
            # preferred_phone picks the mobile line, formatted.
            ("Phone", "+1 555-987-6543"),
            ("Mobile Phone", "555-987-6543"),
            ("Address", "456 Soaring Ave"),
            ("City / State / ZIP", "Glidingville"),
            ("Country", "United States"),
            ("Emergency Contact", "Otto Higgins"),
            ("FAA Certificate Number", "00456"),
            ("Glider Rating", "Student"),
            ("Private Pilot", "Yes"),
            ("Commercial Pilot", "No"),
            ("CFI-G", "No"),
            # Zero hours render as 0, never hidden by truthiness.
            ("Total Flight Hours", "0"),
            ("Glider Flight Hours", "10"),
            ("Recent Flight Hours (24 months)", "0"),
            ("SSA Member Number", "00123"),
            ("Previous Club Memberships", "Sky Club"),
            ("Previous Member at This Club", "Yes"),
            ("Insurance Rejection History", "No"),
            ("Club Rejection History", "Yes"),
            ("Club Rejection Details", "Weather closed the club"),
            ("Aviation Incidents", "No"),
            ("Soaring Goals", "Learn to thermal"),
            ("Availability", "Weekends"),
            ("Comments", "Looking forward to it"),
            ("Agrees to Terms", "Yes"),
            ("Agrees to Safety Rules", "Yes"),
            ("Agrees to Financial Obligations", "Yes"),
        ]
        for label, value in rows:
            self.assertRegex(content, _row_pattern(label, value))
        # Values that share a row or sit after a <br>.
        self.assertIn("Apt 7", content)
        self.assertIn("Maryland", content)
        self.assertIn("21000", content)
        self.assertIn("Brother", content)
        self.assertIn("555-222-3333", content)

    def test_sparse_application_shows_placeholders_and_explicit_no(self):
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                first_name="Sparse",
                last_name="Applicant",
                email="sparse1227@example.com",
                phone="555-000-1111",
                mobile_phone="",
                address_line2="",
                state="",
                zip_code="",
                emergency_contact_name="",
                emergency_contact_relationship="",
                emergency_contact_phone="",
                has_private_pilot=False,
                has_commercial_pilot=False,
                has_cfi=False,
                glider_rating="none",
                pilot_certificate_number="",
                ssa_member_number="",
                total_flight_hours=0,
                glider_flight_hours=0,
                recent_flight_hours=0,
                previous_club_memberships="",
                previous_member_at_this_club=False,
                previous_membership_details="",
                insurance_rejection_history=False,
                insurance_rejection_details="",
                club_rejection_history=False,
                club_rejection_details="",
                aviation_incidents=False,
                aviation_incident_details="",
                soaring_goals="",
                availability="",
                additional_comments="",
                agrees_to_terms=False,
                agrees_to_safety_rules=False,
                agrees_to_financial_obligations=False,
            )
        )
        content = self._content(app)
        blanks = [
            ("Mobile Phone", "Not provided"),
            ("FAA Certificate Number", "Not provided"),
            ("SSA Member Number", "Not provided"),
            ("Previous Club Memberships", "Not provided"),
            ("Insurance Rejection Details", "Not provided"),
            ("Club Rejection Details", "Not provided"),
            ("Aviation Incident Details", "Not provided"),
        ]
        for label, value in blanks:
            self.assertRegex(content, _row_pattern(label, value))
        explicit_no = [
            ("Private Pilot", "No"),
            ("Previous Member at This Club", "No"),
            ("Insurance Rejection History", "No"),
            ("Club Rejection History", "No"),
            ("Aviation Incidents", "No"),
            ("Agrees to Terms", "No"),
            ("Agrees to Safety Rules", "No"),
            ("Agrees to Financial Obligations", "No"),
        ]
        for label, value in explicit_no:
            self.assertRegex(content, _row_pattern(label, value))
        self.assertRegex(content, _row_pattern("Total Flight Hours", "0"))
        # preferred_phone falls back to the plain phone line.
        self.assertRegex(content, _row_pattern("Phone", "+1 555-000-1111"))
        # No emergency contact on record: the row is not rendered at all.
        self.assertNotIn("Emergency Contact:", content)

    def test_director_gets_read_only_view(self):
        self._login(username="director1227", director=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                first_name="Margaret",
                last_name="Higgins",
                email="director-app1227@example.com",
            )
        )
        content = self._content(app)
        self.assertIn("Read-Only Director View", content)
        self.assertIn("Margaret Higgins", content)

    def test_unprivileged_member_gets_403(self):
        self._login()
        app = MembershipApplication.objects.create(
            **_application_data(email="unprivileged-app1227@example.com")
        )
        response = self.client.get(self._detail_url(app))
        self.assertEqual(response.status_code, 403)


class ReviewWorkflowTests(TestCase):
    """End-to-end review POSTs against the detail view (#1227 Scope C)."""

    def setUp(self):
        self.client = Client()
        _ensure_new_member_status_config()

    def _login(self, **role):
        role.setdefault("membership_status", "Full Member")
        username = role.pop("username", "manager1227")
        user = Member.objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password="testpass",
            **role,
        )
        if role.get("member_manager") or role.get("director"):
            user._sync_groups()
        self.client.force_login(user)
        return user

    def _detail_url(self, app):
        return reverse(
            "members:membership_application_detail", args=[app.application_id]
        )

    def _review_post(self, app, action, *, omit=(), **overrides):
        """POST the review form with the stored values and matching snapshots."""
        data = {
            "review_action": action,
            "status": app.status,
            "admin_notes": "",
            "ssa_member_number": app.ssa_member_number,
            "pilot_certificate_number": app.pilot_certificate_number,
            "ssa_member_number_snapshot": app.ssa_member_number,
            "pilot_certificate_number_snapshot": app.pilot_certificate_number,
        }
        for key in omit:
            data.pop(key)
        data.update(overrides)
        return self.client.post(self._detail_url(app), data, follow=True)

    def _messages(self, response):
        return "\n".join(str(message) for message in response.context["messages"])

    def _legacy_faa_app(self, email, **overrides):
        return MembershipApplication.objects.create(
            **_application_data(
                email=email, pilot_certificate_number="PPL: 12345", **overrides
            )
        )

    def test_legacy_faa_correction_workflow_without_ssa_conflict(self):
        manager = self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="legacy1227@example.com", pilot_certificate_number="PPL: 12345"
            )
        )

        # Approval is refused with a field error; nothing is saved.
        response = self._review_post(
            app, "approve", pilot_certificate_number="PPL: 12345"
        )
        self.assertEqual(response.redirect_chain, [])
        text = self._messages(response)
        self.assertIn("Cannot approve", text)
        self.assertIn("digits only", text)
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")
        self.assertEqual(app.status, "pending")
        self.assertIsNone(app.member_account)
        self.assertEqual(Member.objects.exclude(pk=manager.pk).count(), 0)

        # Save Corrections persists the fix with no conflict member present.
        response = self._review_post(
            app,
            "save_corrections",
            pilot_certificate_number="12345",
            pilot_certificate_number_snapshot="PPL: 12345",
        )
        self.assertEqual(len(response.redirect_chain), 1)
        self.assertIn("Corrections saved", self._messages(response))
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "12345")

        # Approval then succeeds and transfers exactly the corrected value.
        response = self._review_post(
            app,
            "approve",
            pilot_certificate_number="12345",
            pilot_certificate_number_snapshot="12345",
        )
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.status, "approved")
        member = app.member_account
        self.assertIsNotNone(member)
        self.assertEqual(member.pilot_certificate_number, "12345")

    def test_clearing_required_faa_is_a_form_error_not_a_bypass(self):
        manager = self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="clear1227@example.com",
                has_private_pilot=True,
                glider_rating="student",
                pilot_certificate_number="12345",
            )
        )
        response = self._review_post(
            app,
            "approve",
            pilot_certificate_number="",
            pilot_certificate_number_snapshot="12345",
        )
        self.assertEqual(response.redirect_chain, [])
        text = self._messages(response)
        self.assertIn("Please provide the FAA pilot certificate number", text)
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "12345")
        self.assertEqual(app.status, "pending")
        self.assertEqual(Member.objects.exclude(pk=manager.pk).count(), 0)

    def test_post_without_identifier_keys_preserves_stored_values(self):
        # Older cached form posts must never erase stored identifiers.
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="staleform1227@example.com",
                ssa_member_number="00123",
                pilot_certificate_number="12345",
            )
        )
        response = self._review_post(
            app,
            "save_notes",
            admin_notes="verified in person",
            omit=(
                "ssa_member_number",
                "pilot_certificate_number",
                "ssa_member_number_snapshot",
                "pilot_certificate_number_snapshot",
            ),
        )
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.ssa_member_number, "00123")
        self.assertEqual(app.pilot_certificate_number, "12345")
        self.assertEqual(app.admin_notes, "verified in person")

    def test_identifier_corrected_while_reviewing_blocks_approval(self):
        manager = self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="mismatch1227@example.com", pilot_certificate_number="11111"
            )
        )
        MembershipApplication.objects.filter(pk=app.pk).update(
            pilot_certificate_number="22222"
        )
        response = self._review_post(
            app,
            "approve",
            pilot_certificate_number="33333",
            pilot_certificate_number_snapshot="22222",
        )
        text = self._messages(response)
        self.assertIn("There was an error processing your review", text)
        self.assertIn("does not match the saved value", text)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(app.pilot_certificate_number, "22222")
        self.assertEqual(Member.objects.exclude(pk=manager.pk).count(), 0)

    def test_approve_with_unsaved_own_correction_points_to_save_flow(self):
        # The reviewer typed a correction straight into the approve form
        # without saving it first: the guard fires, but the message must
        # name the corrective flow (Save Corrections) instead of blaming
        # only a concurrent correction.
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="unsavededit1227@example.com", pilot_certificate_number="11111"
            )
        )
        response = self._review_post(
            app,
            "approve",
            pilot_certificate_number="99999",
            pilot_certificate_number_snapshot="11111",
        )
        text = self._messages(response)
        self.assertIn("There was an error processing your review", text)
        self.assertIn("does not match the saved value", text)
        self.assertIn("Save Corrections", text)
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(app.pilot_certificate_number, "11111")

    def test_stale_save_corrections_keeps_newer_stored_value(self):
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="stalepage1227@example.com", pilot_certificate_number="11111"
            )
        )
        MembershipApplication.objects.filter(pk=app.pk).update(
            pilot_certificate_number="22222"
        )
        response = self._review_post(
            app,
            "save_corrections",
            pilot_certificate_number="33333",
            pilot_certificate_number_snapshot="11111",
        )
        self.assertIn(
            "corrected while this review page was open", self._messages(response)
        )
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "22222")

    def test_need_info_succeeds_with_invalid_stored_identifier(self):
        self._login(member_manager=True)
        app = self._legacy_faa_app("needinfo1227@example.com")
        response = self._review_post(
            app, "need_info", admin_notes="Please send your FAA certificate number."
        )
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.status, "additional_info_needed")
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")

    def test_reject_succeeds_with_invalid_stored_identifier(self):
        self._login(member_manager=True)
        app = self._legacy_faa_app("reject1227@example.com")
        response = self._review_post(app, "reject")
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.status, "rejected")
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")

    def test_waitlist_succeeds_with_invalid_stored_identifier(self):
        self._login(member_manager=True)
        app = self._legacy_faa_app("waitlist1227@example.com")
        response = self._review_post(app, "waitlist")
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.status, "waitlisted")
        self.assertGreaterEqual(app.waitlist_position, 1)
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")

    def test_save_notes_unchanged_invalid_identifier_persists(self):
        self._login(member_manager=True)
        app = self._legacy_faa_app("notes1227@example.com")
        response = self._review_post(app, "save_notes", admin_notes="looks fine")
        self.assertEqual(len(response.redirect_chain), 1)
        self.assertIn("Notes saved successfully.", self._messages(response))
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")
        self.assertEqual(app.admin_notes, "looks fine")

    def test_save_notes_with_edited_invalid_identifier_is_refused(self):
        self._login(member_manager=True)
        app = self._legacy_faa_app("notesbad1227@example.com")
        response = self._review_post(
            app,
            "save_notes",
            admin_notes="looks fine",
            pilot_certificate_number="9999 bad",
            pilot_certificate_number_snapshot="PPL: 12345",
        )
        self.assertEqual(response.redirect_chain, [])
        self.assertIn("digits only", self._messages(response))
        app.refresh_from_db()
        self.assertEqual(app.pilot_certificate_number, "PPL: 12345")
        self.assertEqual(app.status, "pending")

    def test_save_notes_leaves_stored_answers_unchanged(self):
        self._login(member_manager=True)
        app = MembershipApplication.objects.create(
            **_application_data(
                email="regression1227@example.com",
                ssa_member_number="00123",
                pilot_certificate_number="00456",
            )
        )
        response = self._review_post(app, "save_notes", admin_notes="looked good")
        self.assertEqual(len(response.redirect_chain), 1)
        app.refresh_from_db()
        self.assertEqual(app.admin_notes, "looked good")
        self.assertEqual(app.status, "pending")
        # Explicit identifier corrections are the only intended change; a
        # notes-only save touches nothing else.
        self.assertEqual(app.first_name, "John")
        self.assertEqual(app.last_name, "Doe")
        self.assertEqual(app.email, "regression1227@example.com")
        self.assertEqual(app.phone, "555-123-4567")
        self.assertEqual(app.city, "Anytown")
        self.assertEqual(app.state, "CA")
        self.assertEqual(app.ssa_member_number, "00123")
        self.assertEqual(app.pilot_certificate_number, "00456")


@pytest.mark.django_db
class ApprovalBackstopTests(TestCase):
    """``approve_application()`` refuses invalid persisted identifiers."""

    def setUp(self):
        _ensure_new_member_status_config()

    def test_invalid_stored_ssa_blocks_approval(self):
        app = MembershipApplication.objects.create(
            **_application_data(ssa_member_number="PPL: 123")
        )
        with pytest.raises(ValueError, match="not digits-only"):
            app.approve_application()
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(Member.objects.count(), 0)

    def test_invalid_stored_faa_blocks_approval(self):
        app = MembershipApplication.objects.create(
            **_application_data(pilot_certificate_number="abc123")
        )
        with pytest.raises(ValueError, match="not digits-only"):
            app.approve_application()
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(Member.objects.count(), 0)

    def test_ratings_without_faa_number_block_approval(self):
        app = MembershipApplication.objects.create(
            **_application_data(
                has_private_pilot=True,
                glider_rating="student",
                pilot_certificate_number="",
            )
        )
        with pytest.raises(
            ValueError, match="no FAA pilot certificate number is stored"
        ):
            app.approve_application()
        app.refresh_from_db()
        self.assertEqual(app.status, "pending")
        self.assertEqual(Member.objects.count(), 0)

    def test_leading_zeros_survive_approval_verbatim(self):
        app = MembershipApplication.objects.create(
            **_application_data(
                ssa_member_number="00123", pilot_certificate_number="00456"
            )
        )
        app.approve_application()
        member = app.member_account
        self.assertEqual(member.SSA_member_number, "00123")
        self.assertEqual(member.pilot_certificate_number, "00456")


class NormalizeMemberStatesCommandTests(TestCase):
    """Dry-run default and safe write set for the state repair command."""

    def setUp(self):
        self.m_fix = Member.objects.create_user(
            username="fix1227",
            email="fix1227@example.com",
            password="testpass",
            country="US",
            state_code="",
            state_freeform="Maryland",
        )
        self.m_populated = Member.objects.create_user(
            username="populated1227",
            email="populated1227@example.com",
            password="testpass",
            country="US",
            state_code="MD",
            state_freeform="Virginia",
        )
        self.m_unresolvable = Member.objects.create_user(
            username="unresolvable1227",
            email="unresolvable1227@example.com",
            password="testpass",
            country="US",
            state_code="",
            state_freeform="Zzyzx",
        )
        self.m_nonus = Member.objects.create_user(
            username="nonus1227",
            email="nonus1227@example.com",
            password="testpass",
            country="CA",
            state_code="",
            state_freeform="Maryland",
        )
        self.m_clean = Member.objects.create_user(
            username="clean1227",
            email="clean1227@example.com",
            password="testpass",
            country="US",
            state_code="CA",
            state_freeform="",
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("normalize_member_states", *args, stdout=out, stderr=out)
        return out.getvalue()

    def _reload(self):
        for member in (
            self.m_fix,
            self.m_populated,
            self.m_unresolvable,
            self.m_nonus,
            self.m_clean,
        ):
            member.refresh_from_db()

    def test_dry_run_reports_without_writing(self):
        output = self._run()
        self.assertIn("DRY RUN", output)
        self.assertIn("Safe fixes (1)", output)
        self.assertIn(f"Member {self.m_fix.pk}", output)
        self.assertIn("Report (a)", output)
        self.assertIn(f"Member {self.m_unresolvable.pk}", output)
        self.assertIn("Report (b)", output)
        self.assertIn(f"Member {self.m_populated.pk}", output)
        self.assertIn("Conflicting", output)
        # Non-US members are never even reported.
        self.assertNotIn(f"Member {self.m_nonus.pk}", output)
        self._reload()
        self.assertEqual(self.m_fix.state_code, "")
        self.assertEqual(self.m_fix.state_freeform, "Maryland")
        self.assertEqual(self.m_populated.state_code, "MD")
        self.assertEqual(self.m_populated.state_freeform, "Virginia")
        self.assertEqual(self.m_unresolvable.state_freeform, "Zzyzx")

    def test_apply_writes_only_the_safe_set(self):
        output = self._run("--apply")
        self.assertIn("Applied 1 state fix(es).", output)
        self._reload()
        self.assertEqual(self.m_fix.state_code, "MD")
        self.assertEqual(self.m_fix.state_freeform, "")
        # Reported rows are never written.
        self.assertEqual(self.m_populated.state_code, "MD")
        self.assertEqual(self.m_populated.state_freeform, "Virginia")
        self.assertEqual(self.m_unresolvable.state_freeform, "Zzyzx")
        self.assertEqual(self.m_nonus.state_code, "")
        self.assertEqual(self.m_nonus.state_freeform, "Maryland")
        # Populated codes and clean rows are untouched.
        self.assertEqual(self.m_clean.state_code, "CA")

    def test_apply_skips_row_changed_after_plan(self):
        # Fail-closed re-check: a state edit that lands after the plan was
        # built (e.g. an admin fixing the row meanwhile) must be preserved,
        # not overwritten by the --apply write.
        raced = Member.objects.create_user(
            username="race1227",
            email="race1227@example.com",
            password="testpass",
            country="US",
            state_code="",
            state_freeform="Alaska",
        )
        real_normalize = normalize_us_state

        def racing_normalize(value):
            code = real_normalize(value)
            if value == "Alaska":
                # Simulate the concurrent edit: the plan already holds the
                # stale in-memory row, the database has moved on.
                Member.objects.filter(pk=raced.pk).update(
                    state_code="TX", state_freeform=""
                )
            return code

        with patch(
            "members.management.commands.normalize_member_states.normalize_us_state",
            racing_normalize,
        ):
            output = self._run("--apply")

        self.assertIn("Applied 1 state fix(es).", output)
        self.assertIn("Skipped 1 row(s)", output)
        raced.refresh_from_db()
        self.assertEqual(raced.state_code, "TX")
        self.assertEqual(raced.state_freeform, "")


class AuditApplicationIdentifiersCommandTests(TestCase):
    """Report-only audit of invalid legacy identifiers."""

    def _run(self):
        out = io.StringIO()
        call_command("audit_application_identifiers", stdout=out, stderr=out)
        return out.getvalue()

    def test_reports_invalid_identifiers_and_mutates_nothing(self):
        bad = MembershipApplication.objects.create(
            **_application_data(
                email="audit-bad1227@example.com",
                ssa_member_number="PPL: 12345",
                pilot_certificate_number="abc",
            )
        )
        good = MembershipApplication.objects.create(
            **_application_data(
                email="audit-good1227@example.com",
                ssa_member_number="00123",
                pilot_certificate_number="00456",
            )
        )
        output = self._run()
        self.assertIn("ssa_member_number='PPL: 12345'", output)
        self.assertIn("pilot_certificate_number='abc'", output)
        self.assertIn(str(bad.application_id), output)
        self.assertNotIn("00123", output)
        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.ssa_member_number, "PPL: 12345")
        self.assertEqual(bad.pilot_certificate_number, "abc")
        self.assertEqual(good.ssa_member_number, "00123")
        self.assertEqual(good.pilot_certificate_number, "00456")

    def test_clean_database_reports_nothing(self):
        MembershipApplication.objects.create(
            **_application_data(
                email="audit-clean1227@example.com",
                ssa_member_number="00123",
                pilot_certificate_number="00456",
            )
        )
        output = self._run()
        self.assertIn(
            "No membership applications with invalid identifier values.", output
        )
