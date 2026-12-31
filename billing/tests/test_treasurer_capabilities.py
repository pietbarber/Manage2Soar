import pytest
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.urls import reverse

from billing.obligations import treasurer_recipients
from billing.permissions import has_billing_access, require_manual_transaction_access
from logsheet.permissions import has_logsheet_finance_access
from members.models import Member


@pytest.fixture
def treasurer(db, seeded_treasurer_group):
    member = Member.objects.create_user(
        username="capability-treasurer",
        treasurer=True,
        membership_status="Full Member",
    )
    member.groups.add(seeded_treasurer_group)
    return member


@pytest.mark.django_db
def test_treasurer_receives_registered_finance_capabilities(treasurer):
    assert treasurer.has_perm("billing.can_manage_billing")
    assert treasurer.has_perm("logsheet.can_manage_logsheet_finances")
    assert treasurer.has_perm("logsheet.can_export_logsheet_finances")
    assert has_billing_access(treasurer)
    assert has_logsheet_finance_access(treasurer)
    assert has_logsheet_finance_access(treasurer, export=True)


@pytest.mark.django_db
def test_treasurer_group_finance_grant_can_be_revoked_without_removing_export(
    treasurer,
):
    group = Group.objects.get(name="Treasurer")
    manage = Permission.objects.get(
        content_type__app_label="logsheet", codename="can_manage_logsheet_finances"
    )

    assert has_logsheet_finance_access(treasurer)
    group.permissions.remove(manage)
    # Reload to avoid Django's per-instance permission cache.
    treasurer = Member.objects.get(pk=treasurer.pk)
    assert treasurer.treasurer
    assert not treasurer.has_perm("logsheet.can_manage_logsheet_finances")
    assert not has_logsheet_finance_access(treasurer)
    assert treasurer.has_perm("logsheet.can_export_logsheet_finances")
    assert has_logsheet_finance_access(treasurer, export=True)

    group.permissions.add(manage)
    treasurer = Member.objects.get(pk=treasurer.pk)
    assert has_logsheet_finance_access(treasurer)
    assert treasurer.has_perm("logsheet.can_export_logsheet_finances")


@pytest.mark.django_db
def test_non_treasurer_staff_and_ordinary_users_are_denied(db):
    staff = Member.objects.create_user(
        username="finance-staff", is_staff=True, membership_status="Full Member"
    )
    ordinary = Member.objects.create_user(
        username="finance-member", membership_status="Full Member"
    )

    for user in (staff, ordinary):
        assert not has_billing_access(user)
        assert not has_logsheet_finance_access(user)
        with pytest.raises(ValidationError):
            require_manual_transaction_access(user)


@pytest.mark.django_db
def test_inactive_treasurer_is_denied(db):
    inactive = Member.objects.create_user(
        username="inactive-capability-treasurer",
        treasurer=True,
        is_active=False,
        membership_status="Non-Member",
    )
    assert not has_billing_access(inactive)
    assert not has_logsheet_finance_access(inactive)


@pytest.mark.django_db
def test_enabled_treasurer_with_inactive_membership_is_denied(db):
    departed = Member.objects.create_user(
        username="departed-capability-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Non-Member",
    )
    assert not has_billing_access(departed)
    with pytest.raises(ValidationError):
        require_manual_transaction_access(departed)


@pytest.mark.django_db
def test_superuser_keeps_finance_access(db):
    superuser = Member.objects.create_superuser(
        username="finance-superuser", password="test-password"
    )
    assert has_billing_access(superuser)
    assert has_logsheet_finance_access(superuser)
    assert has_logsheet_finance_access(superuser, export=True)


@pytest.mark.django_db
def test_billing_reminders_and_ledger_use_the_explicit_grant(client):
    permission = Permission.objects.get(
        content_type__app_label="billing", codename="can_manage_billing"
    )
    flagged = Member.objects.create_superuser(
        username="flagged-billing-superuser", password="test-password"
    )
    Member.objects.filter(pk=flagged.pk).update(treasurer=True)
    recipient = Member.objects.create_user(
        username="granted-billing-member", membership_status="Full Member"
    )
    recipient.user_permissions.add(permission)
    assert recipient in treasurer_recipients()
    assert flagged not in treasurer_recipients()

    client.force_login(recipient)
    endpoint = reverse("billing:ledger_list")
    assert client.get(endpoint).status_code == 200
    recipient.user_permissions.remove(permission)
    denied = client.get(endpoint)
    assert denied.status_code == 403
    assert b"billing.can_manage_billing" in denied.content
