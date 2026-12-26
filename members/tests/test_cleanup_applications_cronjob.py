"""Tests for the cleanup_applications_cronjob management command (issue #1275)."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from members.models_applications import MembershipApplication


def _application(days_since_review, email, status="approved"):
    return MembershipApplication.objects.create(
        first_name="Pat",
        last_name="Applicant",
        email=email,
        phone="555-123-4567",
        address_line1="123 Main St",
        city="Anytown",
        state="CA",
        zip_code="12345",
        emergency_contact_name="Jane Doe",
        emergency_contact_relationship="Spouse",
        emergency_contact_phone="555-987-6543",
        soaring_goals="Fly",
        agrees_to_terms=True,
        agrees_to_safety_rules=True,
        agrees_to_financial_obligations=True,
        status=status,
        reviewed_at=timezone.now() - timedelta(days=days_since_review),
    )


@pytest.mark.django_db
def test_dry_run_reports_old_approved_application_without_deleting_it():
    old = _application(400, "old.applicant@example.com")
    recent = _application(30, "recent.applicant@example.com")
    out = StringIO()

    call_command("cleanup_applications_cronjob", "--dry-run", stdout=out)

    assert MembershipApplication.objects.filter(pk=old.pk).exists()
    assert MembershipApplication.objects.filter(pk=recent.pk).exists()
    output = out.getvalue()
    assert f"[DRY RUN] Would delete approved application: {old.full_name}" in output
    assert str(old.application_id) in output
    assert str(recent.application_id) not in output
    assert "[DRY RUN] Would delete 1 approved application(s)" in output


@pytest.mark.django_db
def test_without_dry_run_deletes_only_old_approved_applications():
    old = _application(400, "old.applicant@example.com")
    recent = _application(30, "recent.applicant@example.com")
    old_rejected = _application(
        400, "rejected.applicant@example.com", status="rejected"
    )

    call_command("cleanup_applications_cronjob", stdout=StringIO())

    assert MembershipApplication.objects.filter(pk=old_rejected.pk).exists()
    assert not MembershipApplication.objects.filter(pk=old.pk).exists()
    assert MembershipApplication.objects.filter(pk=recent.pk).exists()
