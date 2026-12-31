"""
Tests for logsheet permission utilities

These tests verify that the correct users can unfinalize and edit logsheets
according to the business rules defined in Issue #198.
"""

import pytest
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from logsheet.models import Logsheet, RevisionLog
from logsheet.permissions import can_edit_logsheet, can_unfinalize_logsheet
from members.models import Member


@pytest.mark.django_db
class TestLogsheetPermissions(TestCase):
    def setUp(self):
        """Set up test data for permission tests"""
        # Create test airfield and other required objects
        from logsheet.models import Airfield

        self.airfield = Airfield.objects.create(
            identifier="TEST", name="Test Airfield", is_active=True
        )

        # Create different types of users
        self.superuser = Member.objects.create_user(
            username="superuser",
            email="super@test.com",
            is_superuser=True,
            membership_status="Full Member",
        )

        self.treasurer = Member.objects.create_user(
            username="treasurer",
            email="treasurer@test.com",
            treasurer=True,
            membership_status="Full Member",
        )

        self.webmaster = Member.objects.create_user(
            username="webmaster",
            email="webmaster@test.com",
            webmaster=True,
            membership_status="Full Member",
        )

        self.duty_officer = Member.objects.create_user(
            username="dutyofficer",
            email="do@test.com",
            duty_officer=True,
            membership_status="Full Member",
        )

        self.regular_member = Member.objects.create_user(
            username="regular",
            email="regular@test.com",
            membership_status="Full Member",
        )

        self.non_member = Member.objects.create_user(
            username="nonmember",
            email="nonmember@test.com",
            membership_status="Non-Member",
        )

        unfinalize_permission = Permission.objects.get(
            content_type__app_label="logsheet", codename="can_unfinalize_logsheet"
        )
        self.treasurer.user_permissions.add(unfinalize_permission)
        self.webmaster.user_permissions.add(unfinalize_permission)

        # Create test logsheet
        from datetime import date

        self.logsheet = Logsheet.objects.create(
            log_date=date.today(),
            airfield=self.airfield,
            created_by=self.duty_officer,
            finalized=False,
        )

    def test_inactive_accounts_cannot_edit_or_unfinalize(self):
        for user in (self.superuser, self.treasurer, self.webmaster, self.duty_officer):
            with self.subTest(user=user.username):
                user.is_active = False
                self.logsheet.finalized = False
                self.assertFalse(can_edit_logsheet(user, self.logsheet))
                self.logsheet.finalized = True
                self.assertFalse(can_unfinalize_logsheet(user, self.logsheet))
                self.assertFalse(can_edit_logsheet(user, self.logsheet))

    def test_unauthenticated_user_cannot_unfinalize(self):
        """Test that None or unauthenticated user cannot unfinalize"""
        self.assertFalse(can_unfinalize_logsheet(None, self.logsheet))

        # Create an unauthenticated user mock
        class UnauthenticatedUser:
            is_authenticated = False

        unauth_user = UnauthenticatedUser()
        self.assertFalse(can_unfinalize_logsheet(unauth_user, self.logsheet))

    def test_superuser_can_unfinalize(self):
        """Test that superusers can always unfinalize logsheets"""
        self.logsheet.finalized = True
        self.logsheet.save()

        self.assertTrue(can_unfinalize_logsheet(self.superuser, self.logsheet))

    def test_treasurer_can_unfinalize(self):
        """Test that an explicitly granted treasurer can unfinalize logsheets."""
        self.logsheet.finalized = True
        self.logsheet.save()

        self.assertTrue(can_unfinalize_logsheet(self.treasurer, self.logsheet))

    def test_webmaster_can_unfinalize(self):
        """Test that an explicitly granted webmaster can unfinalize logsheets."""
        self.logsheet.finalized = True
        self.logsheet.save()

        self.assertTrue(can_unfinalize_logsheet(self.webmaster, self.logsheet))

    def test_original_finalizer_can_unfinalize(self):
        """Test that the person who finalized the logsheet can unfinalize it"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create revision log entry showing duty_officer finalized it
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        self.assertTrue(can_unfinalize_logsheet(self.duty_officer, self.logsheet))

    def test_regular_member_cannot_unfinalize(self):
        """Test that regular members cannot unfinalize logsheets they didn't finalize"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create a revision log showing that someone else finalized it
        # (duty officer finalized it, but regular member is trying to unfinalize)
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        self.assertFalse(can_unfinalize_logsheet(self.regular_member, self.logsheet))

    def test_non_member_cannot_unfinalize(self):
        """Test that non-members cannot unfinalize logsheets"""
        self.logsheet.finalized = True
        self.logsheet.save()

        self.assertFalse(can_unfinalize_logsheet(self.non_member, self.logsheet))

    def test_wrong_finalizer_cannot_unfinalize(self):
        """Test that users who didn't finalize the logsheet cannot unfinalize it"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create revision log showing someone else finalized it
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        # Regular member who didn't finalize it cannot unfinalize
        self.assertFalse(can_unfinalize_logsheet(self.regular_member, self.logsheet))

    def test_multiple_finalization_revisions(self):
        """Test that only the most recent finalizer can unfinalize"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create multiple revision entries (simulate re-finalization)
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.regular_member,
            note="Logsheet returned to revised state",
        )

        latest = RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.regular_member,
            note="Logsheet finalized",
        )
        first_finalization = (
            RevisionLog.objects.filter(
                logsheet=self.logsheet, note="Logsheet finalized"
            )
            .exclude(pk=latest.pk)
            .get()
        )
        latest.revised_at = first_finalization.revised_at
        latest.save(update_fields=["revised_at"])

        # Explicitly verify the most recent finalizer; ordinary role access cannot mask it.
        self.assertTrue(can_unfinalize_logsheet(self.regular_member, self.logsheet))
        # The original finalizer (duty_officer) should not be able to unfinalize
        self.assertFalse(can_unfinalize_logsheet(self.duty_officer, self.logsheet))
        self.regular_member.is_active = False
        self.assertFalse(can_unfinalize_logsheet(self.regular_member, self.logsheet))

    def test_explicit_unfinalize_permission_grants_access(self):
        self.logsheet.finalized = True
        self.logsheet.save()
        permission = Permission.objects.get(
            content_type__app_label="logsheet", codename="can_unfinalize_logsheet"
        )
        self.regular_member.user_permissions.add(permission)
        self.assertTrue(can_unfinalize_logsheet(self.regular_member, self.logsheet))

    def test_unfinalize_grant_revocation_overrides_legacy_role_flag(self):
        self.logsheet.finalized = True
        self.logsheet.save()
        permission = Permission.objects.get(
            content_type__app_label="logsheet", codename="can_unfinalize_logsheet"
        )
        self.treasurer.user_permissions.remove(permission)
        treasurer = Member.objects.get(pk=self.treasurer.pk)
        self.assertTrue(treasurer.treasurer)
        self.assertFalse(can_unfinalize_logsheet(treasurer, self.logsheet))

    def test_can_edit_unfinalized_logsheet(self):
        """Test that anyone can edit an unfinalized logsheet"""
        self.logsheet.finalized = False
        self.logsheet.save()

        # All authenticated users should be able to edit unfinalized logsheets
        self.assertTrue(can_edit_logsheet(self.regular_member, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.duty_officer, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.treasurer, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.webmaster, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.superuser, self.logsheet))

    def test_can_edit_finalized_logsheet_with_permission(self):
        """Test that authorized users can edit finalized logsheets"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create revision log showing duty_officer finalized it
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        # Authorized users should be able to edit finalized logsheets
        self.assertTrue(can_edit_logsheet(self.superuser, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.treasurer, self.logsheet))
        self.assertTrue(can_edit_logsheet(self.webmaster, self.logsheet))
        self.assertTrue(
            can_edit_logsheet(self.duty_officer, self.logsheet)
        )  # original finalizer

    def test_cannot_edit_finalized_logsheet_without_permission(self):
        """Test that unauthorized users cannot edit finalized logsheets"""
        self.logsheet.finalized = True
        self.logsheet.save()

        # Create revision log showing someone else finalized it
        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        # Unauthorized users should not be able to edit finalized logsheets
        self.assertFalse(can_edit_logsheet(self.regular_member, self.logsheet))
        self.assertFalse(can_edit_logsheet(self.non_member, self.logsheet))

    def test_unauthenticated_cannot_edit(self):
        """Test that unauthenticated users cannot edit any logsheet"""
        # Test with unfinalized logsheet
        self.logsheet.finalized = False
        self.logsheet.save()
        self.assertFalse(can_edit_logsheet(None, self.logsheet))

        # Test with finalized logsheet
        self.logsheet.finalized = True
        self.logsheet.save()
        self.assertFalse(can_edit_logsheet(None, self.logsheet))

    def test_multiple_roles_still_work(self):
        """Test that explicit capability grants work alongside role flags."""
        # Create user with multiple roles
        multi_role_user = Member.objects.create_user(
            username="multirole",
            email="multi@test.com",
            treasurer=True,
            webmaster=True,
            duty_officer=True,
            membership_status="Full Member",
        )
        multi_role_user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="logsheet", codename="can_unfinalize_logsheet"
            )
        )

        self.logsheet.finalized = True
        self.logsheet.save()

        # Should be able to unfinalize due to any of the roles
        self.assertTrue(can_unfinalize_logsheet(multi_role_user, self.logsheet))
        self.assertTrue(can_edit_logsheet(multi_role_user, self.logsheet))

    def test_webmaster_sees_revise_button_for_finalized_logsheet(self):
        """Authorized webmasters should see the revise action in the manage UI."""
        self.logsheet.finalized = True
        self.logsheet.save()

        RevisionLog.objects.create(
            logsheet=self.logsheet,
            revised_by=self.duty_officer,
            note="Logsheet finalized",
        )

        self.client.force_login(self.webmaster)
        response = self.client.get(reverse("logsheet:manage", args=[self.logsheet.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Revise Logsheet")
