from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.urls import reverse

from members.admin import CustomMemberCreationForm, MemberAdmin
from members.models import Member
from siteconfig.models import MembershipStatus


@pytest.mark.django_db
def test_admin_creation_form_allows_passwordless_member_with_setup_email():
    form = CustomMemberCreationForm(
        data={
            "username": "newpilot",
            "email": "newpilot@example.com",
            "first_name": "New",
            "last_name": "Pilot",
            "password1": "",
            "password2": "",
            "send_account_setup_email": True,
        }
    )

    assert form.is_valid(), form.errors
    member = form.save()
    assert not member.has_usable_password()
    assert member.glider_rating == "student"


@pytest.mark.django_db
@pytest.mark.parametrize("creation_rating", [None, "private"])
def test_membership_manager_can_set_and_update_glider_rating(
    client, django_capture_on_commit_callbacks, creation_rating
):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    with django_capture_on_commit_callbacks(execute=True):
        manager = Member.objects.create_user(
            username="ratingmanager",
            membership_status="Full Member",
            member_manager=True,
        )
    assert manager.is_active and manager.is_staff and not manager.is_superuser
    assert manager.groups.filter(name="Member Managers").exists()
    assert not manager.user_permissions.exists()
    client.force_login(manager)

    def submit(url, page, data):
        for inline in page.context["inline_admin_formsets"]:
            prefix = inline.formset.prefix
            data[f"{prefix}-TOTAL_FORMS"] = 0
            data[f"{prefix}-INITIAL_FORMS"] = 0
        response = client.post(url, data)
        assert response.status_code == 302, response.context["errors"]

    add_url = reverse("admin:members_member_add")
    page = client.get(add_url)
    assert page.status_code == 200
    initial_rating = page.context["adminform"].form["glider_rating"].value()
    assert initial_rating == "student"
    expected_rating = creation_rating or initial_rating
    data = {
        "username": "ratingpilot",
        "glider_rating": expected_rating,
        "email": "ratingpilot@example.com",
        "send_account_setup_email": "on",
    }
    submit(add_url, page, data)
    member = Member.objects.get(username="ratingpilot")
    assert member.glider_rating == expected_rating

    change_url = reverse("admin:members_member_change", args=[member.pk])
    page = client.get(change_url)
    assert page.status_code == 200
    assert page.context["adminform"].form["glider_rating"].value() == expected_rating
    data = {
        "username": member.username,
        "email": member.email,
        "membership_status": member.membership_status,
        "date_joined_0": member.date_joined.strftime("%Y-%m-%d"),
        "date_joined_1": member.date_joined.strftime("%H:%M:%S"),
        "glider_rating": "commercial",
        "contact_visibility_email": "inherit",
        "contact_visibility_phone": "inherit",
        "contact_visibility_address": "inherit",
        "is_staff": "on",
        "is_superuser": "on",
    }
    submit(change_url, page, data)
    member.refresh_from_db()
    assert member.glider_rating == "commercial"
    assert not (member.is_staff or member.is_superuser)
    page = client.get(change_url)
    assert page.context["adminform"].form["glider_rating"].value() == "commercial"


@pytest.mark.django_db
def test_admin_creation_form_preserves_supplied_password():
    form = CustomMemberCreationForm(
        data={
            "username": "passwordpilot",
            "email": "passwordpilot@example.com",
            "first_name": "Password",
            "last_name": "Pilot",
            "password1": "A-strong-admin-password-979",
            "password2": "A-strong-admin-password-979",
            "send_account_setup_email": False,
        }
    )

    assert form.is_valid(), form.errors
    member = form.save()
    assert member.check_password("A-strong-admin-password-979")


@pytest.mark.django_db
def test_admin_sends_setup_email_only_when_creating_member(
    django_capture_on_commit_callbacks,
):
    form = CustomMemberCreationForm(
        data={
            "username": "newpilot",
            "email": "newpilot@example.com",
            "first_name": "New",
            "last_name": "Pilot",
            "password1": "",
            "password2": "",
            "send_account_setup_email": True,
        }
    )
    assert form.is_valid(), form.errors
    member = form.save(commit=False)
    member_admin = MemberAdmin(Member, AdminSite())

    with patch("members.admin.send_account_setup_email") as send_email:
        with django_capture_on_commit_callbacks(execute=True):
            member_admin.save_model(MagicMock(), member, form, change=False)
            send_email.assert_not_called()
        send_email.assert_called_once_with(member)

        member_admin.save_model(MagicMock(), member, form, change=True)
        send_email.assert_called_once_with(member)


@pytest.mark.django_db
def test_admin_does_not_send_setup_email_when_option_is_unchecked(
    django_capture_on_commit_callbacks,
):
    form = CustomMemberCreationForm(
        data={
            "username": "noinvite",
            "email": "noinvite@example.com",
            "first_name": "No",
            "last_name": "Invite",
            "password1": "A-strong-admin-password-979",
            "password2": "A-strong-admin-password-979",
            "send_account_setup_email": False,
        }
    )
    assert form.is_valid(), form.errors
    member = form.save(commit=False)
    member_admin = MemberAdmin(Member, AdminSite())

    with patch("members.admin.send_account_setup_email") as send_email:
        with django_capture_on_commit_callbacks(execute=True):
            member_admin.save_model(MagicMock(), member, form, change=False)
        send_email.assert_not_called()


@pytest.mark.django_db
def test_admin_creation_form_requires_email_when_sending_setup_email():
    form = CustomMemberCreationForm(
        data={
            "username": "newpilot",
            "email": "",
            "first_name": "New",
            "last_name": "Pilot",
            "password1": "",
            "password2": "",
            "send_account_setup_email": True,
        }
    )

    assert not form.is_valid()
    assert "email" in form.errors


@pytest.mark.django_db
def test_admin_creation_form_requires_password_confirmation_without_setup_email():
    form = CustomMemberCreationForm(
        data={
            "username": "halfpassword",
            "email": "halfpassword@example.com",
            "first_name": "Half",
            "last_name": "Password",
            "password1": "A-strong-admin-password-979",
            "password2": "",
            "send_account_setup_email": False,
        }
    )

    assert not form.is_valid()
    assert "password2" in form.errors
