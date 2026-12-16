from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from members.forms import SetPasswordForm
from members.models import Biography
from members.utils.membership import clear_active_membership_statuses_cache
from siteconfig.models import (
    MembershipStatus,
    SiteConfiguration,
    default_member_profile_field_policies,
)

User = get_user_model()


@pytest.mark.django_db
def test_login_shows_invalid_credentials_error(client):
    response = client.post(
        reverse("login"),
        {"username": "missing-user", "password": "wrong-password"},
    )

    assert response.status_code == 200
    assert b"Please enter a correct username and password" in response.content


@pytest.mark.django_db
def test_login_preserves_username_on_invalid_credentials(client):
    response = client.post(
        reverse("login"),
        {"username": "missing-user", "password": "wrong-password"},
    )

    assert response.status_code == 200
    assert b'value="missing-user"' in response.content
    assert b'value="wrong-password"' not in response.content


@pytest.mark.django_db
def test_biography_view_shows_biography(client):
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
    )
    user = User.objects.create_user(
        username="jdoe",
        password="password",
        first_name="John",
        last_name="Doe",
        membership_status="Full Member",
    )
    Biography.objects.create(member=user, content="<p>Hello!</p>")
    client.force_login(user)  # ✅ log in as the test user
    url = reverse("members:biography_view", args=[user.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert b"Hello!" in response.content


@pytest.mark.django_db
def test_biography_view_returns_404_for_missing_user(client):
    user = User.objects.create_user(
        username="testuser", password="pass", membership_status="Full Member"
    )
    client.force_login(user)  # ✅ Must be logged in to even trigger the 404
    # assuming this ID doesn't exist
    url = reverse("members:biography_view", args=[99999])
    response = client.get(url)
    assert response.status_code == 404


@pytest.mark.django_db
def test_staff_can_edit_biography_when_member_policy_is_disabled(client):
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
    )
    policies = config.member_profile_field_policies
    policies["biography"] = "disabled"
    config.save(update_fields=["member_profile_field_policies"])
    staff = User.objects.create_superuser(
        username="staff", email="staff@example.com", password="password"
    )
    member = User.objects.create_user(
        username="member", membership_status="Full Member"
    )
    client.force_login(staff)

    response = client.post(
        reverse("members:biography_view", args=[member.pk]),
        {"content": "<p>Staff update</p>"},
    )

    assert response.status_code == 302
    assert member.biography.content == "<p>Staff update</p>"

    response = client.get(reverse("members:member_view", args=[member.pk]))

    assert response.status_code == 200
    assert b"Edit Biography" in response.content


@pytest.mark.django_db
def test_set_password_get_shows_form(client, django_user_model):
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
    )
    user = django_user_model.objects.create_user(
        username="tester",
        password="oldpass",
        # Must be an active status in siteconfig.MembershipStatus
        membership_status="Full Member",
        is_superuser=False,
    )
    client.force_login(user)
    url = reverse("members:set_password")
    response = client.get(url)
    assert response.status_code == 200
    assert b"New password" in response.content


@pytest.mark.django_db
def test_set_password_mismatched_passwords(client, django_user_model):
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
    )
    user = django_user_model.objects.create_user(
        username="tester2",
        password="initial",
        membership_status="Full Member",
        is_superuser=False,
    )
    client.force_login(user)
    url = reverse("members:set_password")

    response = client.post(
        url,
        {
            "new_password1": "newpass123",
            "new_password2": "wrongpass456",  # mismatch on purpose
        },
    )

    assert response.status_code == 200  # Form should re-render with errors

    # 🕵️ Use this temporarily to inspect what error string is returned
    print(response.content.decode())

    # ✅ Adjust this to match the actual error message used in your form
    assert (
        b"Passwords must match" in response.content
        or b"do not match" in response.content.lower()
    )


@pytest.mark.django_db
def test_set_password_sends_security_notification(
    client, django_user_model, django_capture_on_commit_callbacks
):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True, "sort_order": 1}
    )
    clear_active_membership_statuses_cache()
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
    )
    user = django_user_model.objects.create_user(
        username="password_notification",
        email="member@example.com",
        password="oldpass",
        membership_status="Full Member",
    )
    client.force_login(user)

    with patch("members.views._send_account_security_email") as send_email:
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                reverse("members:set_password"),
                {
                    "new_password1": "new-password-123",
                    "new_password2": "new-password-123",
                },
            )

    assert response.status_code == 302
    user.refresh_from_db()
    assert user.check_password("new-password-123")
    send_email.assert_called_once_with(
        "member@example.com",
        "Your Manage2Soar password changed",
        "Your Manage2Soar password was changed. If you did not make this change, "
        "contact a club manager immediately.",
    )


@pytest.mark.django_db
def test_set_password_does_not_overwrite_concurrent_member_updates(
    client, django_user_model
):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True, "sort_order": 1}
    )
    clear_active_membership_statuses_cache()
    policies = default_member_profile_field_policies()
    policies["password"] = "direct"
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
        member_profile_field_policies=policies,
    )
    member = django_user_model.objects.create_user(
        username="password_stale_member",
        email="old@example.com",
        password="old-password",
        membership_status="Full Member",
    )
    client.force_login(member)
    real_is_valid = SetPasswordForm.is_valid

    def is_valid_with_concurrent_update(form):
        valid = real_is_valid(form)
        if valid:
            django_user_model.objects.filter(pk=member.pk).update(
                email="confirmed@example.com",
                pending_email="pending@example.com",
            )
        return valid

    with patch(
        "members.views.SetPasswordForm.is_valid", is_valid_with_concurrent_update
    ):
        response = client.post(
            reverse("members:set_password"),
            {
                "new_password1": "new-password-123",
                "new_password2": "new-password-123",
            },
        )

    assert response.status_code == 302
    member.refresh_from_db()
    assert member.check_password("new-password-123")
    assert member.email == "confirmed@example.com"
    assert member.pending_email == "pending@example.com"


@pytest.mark.django_db
def test_tinymce_upload_rejects_anonymous(client):
    url = reverse("members:tinymce_image_upload")
    image_data = SimpleUploadedFile("test.jpg", b"fake", content_type="image/jpeg")
    response = client.post(url, {"file": image_data})
    assert response.status_code in (302, 403)


@pytest.mark.django_db
def test_tinymce_upload_accepts_image(client, django_user_model, settings):
    user = django_user_model.objects.create_user(
        username="tester",
        password="oldpass",
        # Must be an active status in siteconfig.MembershipStatus
        membership_status="Full Member",
        is_superuser=False,
    )
    client.force_login(user)
    url = reverse("members:tinymce_image_upload")

    image_data = SimpleUploadedFile(
        "test.jpg", b"fake-image-content", content_type="image/jpeg"
    )
    response = client.post(url, {"file": image_data})

    assert response.status_code == 200
    assert "location" in response.json()
    location = response.json()["location"]
    # Accept either local or cloud storage URLs
    assert (
        location.startswith("/media/")
        or location.startswith("http://")
        or location.startswith("https://")
    )


@pytest.mark.django_db
def test_member_list_uses_dynamic_configured_status_checkboxes(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.create(name="Guest Pilot", is_active=False, sort_order=20)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="activeperson",
        password="password",
        first_name="Active",
        last_name="Person",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="guestperson",
        password="password",
        first_name="Guest",
        last_name="Person",
        membership_status="Guest Pilot",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"))

    assert response.status_code == 200
    assert b'value="Aero Member"' in response.content
    assert b'value="Guest Pilot"' in response.content
    assert b"Active Person" in response.content
    assert b"Guest Person" not in response.content


@pytest.mark.django_db
def test_member_list_filters_by_custom_status_value(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.create(name="Guest Pilot", is_active=False, sort_order=20)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer2",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="activeonly",
        password="password",
        first_name="Active",
        last_name="Only",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="guestonly",
        password="password",
        first_name="Guest",
        last_name="Only",
        membership_status="Guest Pilot",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"status": "Guest Pilot"})

    assert response.status_code == 200
    assert b"Guest Only" in response.content
    assert b"Active Only" not in response.content
    assert b"(1 member)" in response.content

    empty = client.get(reverse("members:member_list"), {"status_filter_applied": "1"})
    assert b"(0 members)" in empty.content

    restored = client.get(reverse("members:member_list"))
    assert b"(2 members)" in restored.content


@pytest.mark.django_db
def test_member_list_supports_legacy_active_status_filter_value(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.create(name="Guest Pilot", is_active=False, sort_order=20)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer_legacy_active",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyactive",
        password="password",
        first_name="Legacy",
        last_name="Active",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyinactive",
        password="password",
        first_name="Legacy",
        last_name="Inactive",
        membership_status="Guest Pilot",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"status": "active"})

    assert response.status_code == 200
    assert b"Legacy Active" in response.content
    assert b"Legacy Inactive" not in response.content


@pytest.mark.django_db
def test_member_list_supports_legacy_inactive_status_filter_value(client):
    MembershipStatus.objects.filter(name="Inactive").delete()
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.create(name="Guest Pilot", is_active=False, sort_order=20)
    MembershipStatus.objects.create(name="Visitor", is_active=False, sort_order=30)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer_legacy_inactive",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyactive2",
        password="password",
        first_name="Legacy",
        last_name="Active Two",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyguest",
        password="password",
        first_name="Legacy",
        last_name="Guest",
        membership_status="Guest Pilot",
    )
    User.objects.create_user(
        username="legacyvisitor",
        password="password",
        first_name="Legacy",
        last_name="Visitor",
        membership_status="Visitor",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"status": "inactive"})

    assert response.status_code == 200
    assert b"Legacy Active Two" not in response.content
    assert b"Legacy Guest" in response.content
    assert b"Legacy Visitor" in response.content


@pytest.mark.django_db
def test_member_list_legacy_inactive_prefers_literal_inactive_status(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.get_or_create(
        name="Inactive", defaults={"is_active": False, "sort_order": 20}
    )
    MembershipStatus.objects.get_or_create(
        name="Pending", defaults={"is_active": False, "sort_order": 30}
    )
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer_legacy_literal_inactive",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyliteralinactive",
        password="password",
        first_name="Legacy",
        last_name="Literal Inactive",
        membership_status="Inactive",
    )
    User.objects.create_user(
        username="legacypending",
        password="password",
        first_name="Legacy",
        last_name="Pending",
        membership_status="Pending",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"status": "inactive"})

    assert response.status_code == 200
    assert b"Legacy Literal Inactive" in response.content
    assert b"Legacy Pending" not in response.content


@pytest.mark.django_db
def test_member_list_supports_legacy_nonmember_status_filter_value(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    MembershipStatus.objects.get_or_create(
        name="Non-Member", defaults={"is_active": False, "sort_order": 20}
    )
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer_legacy_nonmember",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacynonmember",
        password="password",
        first_name="Legacy",
        last_name="NonMember",
        membership_status="Non-Member",
    )
    User.objects.create_user(
        username="legacyactivemember",
        password="password",
        first_name="Legacy",
        last_name="Active Member",
        membership_status="Aero Member",
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"status": "nonmember"})

    assert response.status_code == 200
    assert b"Legacy NonMember" in response.content
    assert b"Legacy Active Member" not in response.content


@pytest.mark.django_db
def test_member_list_uses_dynamic_role_checkboxes(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer3",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="mgruser",
        password="password",
        first_name="Manager",
        last_name="Person",
        membership_status="Aero Member",
        member_manager=True,
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"))

    assert response.status_code == 200
    assert b'value="member_manager"' in response.content


@pytest.mark.django_db
def test_member_list_filters_by_dynamic_role_value(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer4",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="mgronly",
        password="password",
        first_name="Manager",
        last_name="Only",
        membership_status="Aero Member",
        member_manager=True,
    )
    User.objects.create_user(
        username="norole",
        password="password",
        first_name="No",
        last_name="Role",
        membership_status="Aero Member",
        member_manager=False,
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"role": "member_manager"})

    assert response.status_code == 200
    assert b"Manager Only" in response.content
    assert b"No Role" not in response.content


@pytest.mark.django_db
def test_member_list_supports_legacy_dutyofficer_role_filter_value(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer_legacy_role",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="legacyduty",
        password="password",
        first_name="Legacy",
        last_name="Duty",
        membership_status="Aero Member",
        duty_officer=True,
    )
    User.objects.create_user(
        username="legacynotduty",
        password="password",
        first_name="Legacy",
        last_name="Not Duty",
        membership_status="Aero Member",
        duty_officer=False,
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"), {"role": "dutyofficer"})

    assert response.status_code == 200
    assert b"Legacy Duty" in response.content
    assert b"Legacy Not Duty" not in response.content


@pytest.mark.django_db
def test_member_list_hides_roles_without_members(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer5",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="mgrpresent",
        password="password",
        first_name="Manager",
        last_name="Present",
        membership_status="Aero Member",
        member_manager=True,
    )

    client.force_login(viewer)
    response = client.get(reverse("members:member_list"))

    assert response.status_code == 200
    assert b'value="member_manager"' in response.content
    assert b'value="towpilot"' not in response.content


@pytest.mark.django_db
def test_member_list_explicit_empty_status_selection_shows_no_members(client):
    MembershipStatus.objects.create(name="Aero Member", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="viewer6",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Aero Member",
    )
    User.objects.create_user(
        username="activevisible",
        password="password",
        first_name="Active",
        last_name="Visible",
        membership_status="Aero Member",
    )

    client.force_login(viewer)
    response = client.get(
        reverse("members:member_list"),
        {"status_filter_applied": "1"},
    )

    assert response.status_code == 200
    assert b"Active Visible" not in response.content
    assert b"No members found" in response.content


@pytest.mark.django_db
def test_member_view_status_badge_uses_configured_active_statuses(client):
    MembershipStatus.objects.create(name="Club Pilot", is_active=True, sort_order=10)
    MembershipStatus.objects.create(name="Grounded", is_active=False, sort_order=20)
    clear_active_membership_statuses_cache()

    viewer = User.objects.create_user(
        username="memberviewviewer",
        password="password",
        first_name="View",
        last_name="User",
        membership_status="Club Pilot",
    )
    active_member = User.objects.create_user(
        username="activeprofile",
        password="password",
        first_name="Active",
        last_name="Profile",
        membership_status="Club Pilot",
    )
    inactive_member = User.objects.create_user(
        username="inactiveprofile",
        password="password",
        first_name="Inactive",
        last_name="Profile",
        membership_status="Grounded",
    )

    client.force_login(viewer)

    active_response = client.get(
        reverse("members:member_view", args=[active_member.pk])
    )
    assert active_response.status_code == 200
    assert b"badge bg-light text-dark fs-6" in active_response.content
    assert b"Club Pilot" in active_response.content

    inactive_response = client.get(
        reverse("members:member_view", args=[inactive_member.pk])
    )
    assert inactive_response.status_code == 200
    assert b"badge bg-secondary fs-6" in inactive_response.content
    assert b"Grounded" in inactive_response.content


@pytest.mark.django_db
@override_settings(TESTING=True)
def test_pydenticon_view_serves_existing_id_based_avatar(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    member = django_user_model.objects.create_user(
        username="avatar_user",
        password="pass",
        membership_status="Full Member",
    )
    relative_path = f"generated_avatars/by-member-id/profile_{member.pk}.png"
    target = tmp_path / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"legacy-avatar-bytes")

    response = client.get(reverse("pydenticon", kwargs={"member_id": member.pk}))

    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    content = b"".join(response.streaming_content)
    assert content == b"legacy-avatar-bytes"


@pytest.mark.django_db
@override_settings(TESTING=True)
def test_pydenticon_view_generates_missing_avatar_with_username_seed(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    member = django_user_model.objects.create_user(
        username="seed_user",
        password="pass",
        membership_status="Full Member",
    )
    relative_path = f"generated_avatars/by-member-id/profile_{member.pk}.png"
    target = tmp_path / relative_path

    from unittest import mock

    from members.views import pydenticon_view

    def _fake_generate(username, path):
        assert username == "seed_user"
        assert path == relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"generated-bytes")

    with mock.patch("members.views.generate_identicon", side_effect=_fake_generate):
        response = client.get(reverse("pydenticon", kwargs={"member_id": member.pk}))

    assert response.status_code == 200
    content = b"".join(response.streaming_content)
    assert content == b"generated-bytes"


@pytest.mark.django_db
@override_settings(TESTING=True)
def test_pydenticon_view_uses_by_member_id_namespace_avoids_numeric_username_collision(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    target = django_user_model.objects.create_user(
        username="target_user",
        password="pass",
        membership_status="Full Member",
    )
    collider = django_user_model.objects.create_user(
        username=str(target.pk),
        password="pass",
        membership_status="Full Member",
    )
    legacy_collision_path = f"generated_avatars/profile_{collider.username}.png"
    legacy_target = tmp_path / legacy_collision_path
    legacy_target.parent.mkdir(parents=True, exist_ok=True)
    legacy_target.write_bytes(b"legacy-collision-bytes")

    id_path = f"generated_avatars/by-member-id/profile_{target.pk}.png"
    id_target = tmp_path / id_path
    id_target.parent.mkdir(parents=True, exist_ok=True)
    id_target.write_bytes(b"expected-id-avatar-bytes")

    response = client.get(reverse("pydenticon", kwargs={"member_id": target.pk}))

    assert response.status_code == 200
    assert b"".join(response.streaming_content) == b"expected-id-avatar-bytes"


@override_settings(TESTING=True)
@pytest.mark.django_db
def test_pydenticon_view_returns_404_for_unknown_member(client):
    response = client.get(reverse("pydenticon", kwargs={"member_id": 99999}))
    assert response.status_code == 404


@override_settings(TESTING=True)
@pytest.mark.django_db
def test_pydenticon_view_returns_404_when_generation_fails(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    member = django_user_model.objects.create_user(
        username="fail_user",
        password="pass",
        membership_status="Full Member",
    )

    from unittest import mock

    with mock.patch(
        "members.views.generate_identicon", side_effect=OSError("storage down")
    ):
        response = client.get(reverse("pydenticon", kwargs={"member_id": member.pk}))

    assert response.status_code == 404


@override_settings(TESTING=True)
@pytest.mark.django_db
def test_pydenticon_view_returns_404_when_storage_exists_check_fails(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    member = django_user_model.objects.create_user(
        username="exists_fail_user",
        password="pass",
        membership_status="Full Member",
    )

    from unittest import mock

    with mock.patch(
        "members.views.default_storage.exists", side_effect=OSError("gcs down")
    ):
        response = client.get(reverse("pydenticon", kwargs={"member_id": member.pk}))

    assert response.status_code == 404


@override_settings(TESTING=True)
@pytest.mark.django_db
def test_pydenticon_view_returns_404_when_storage_open_fails(
    client, django_user_model, settings, tmp_path
):
    settings.MEDIA_ROOT = str(tmp_path)
    member = django_user_model.objects.create_user(
        username="open_fail_user",
        password="pass",
        membership_status="Full Member",
    )

    relative_path = f"generated_avatars/by-member-id/profile_{member.pk}.png"
    target = tmp_path / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"preseeded-avatar")

    from unittest import mock

    with mock.patch(
        "members.views.default_storage.open", side_effect=Exception("gcs forbidden")
    ):
        response = client.get(reverse("pydenticon", kwargs={"member_id": member.pk}))

    assert response.status_code == 404
