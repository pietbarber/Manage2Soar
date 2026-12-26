"""Profile photo uploads through ``members.views.member_view`` (issue #1316)."""

from io import BytesIO
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image

from members.models import Member
from siteconfig.models import SiteConfiguration, default_member_profile_field_policies

SUCCESS_MESSAGE = "Profile photo updated."


def jpeg_bytes(width, height):
    buffer = BytesIO()
    Image.new("RGB", (width, height), color="blue").save(buffer, format="JPEG")
    return buffer.getvalue()


def upload(content, name="new_photo.jpg"):
    return SimpleUploadedFile(name, content, content_type="image/jpeg")


def stored_files(media_root):
    return sorted(p.name for p in Path(media_root).rglob("*") if p.is_file())


def photo_names(member):
    member.refresh_from_db()
    return (
        member.profile_photo.name,
        member.profile_photo_medium.name,
        member.profile_photo_small.name,
    )


@pytest.fixture
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


@pytest.fixture
def site_config(db):
    """Self-service on, with the default ``direct`` profile-photo policy."""
    return SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
        member_profile_self_service_enabled=True,
        member_profile_field_policies=default_member_profile_field_policies(),
    )


@pytest.fixture
def member(site_config, media_root):
    """A member who already has a profile photo and both thumbnails."""
    member = Member.objects.create_user(
        username="photo_owner", password="pw", membership_status="Full Member"
    )
    for field in ("profile_photo", "profile_photo_medium", "profile_photo_small"):
        getattr(member, field).save("old.jpg", ContentFile(jpeg_bytes(64, 64)), False)
    member.save()
    return member


def post_photo(client, member, content, as_user=None):
    client.force_login(as_user or member)
    return client.post(
        reverse("members:member_view", args=[member.pk]),
        {"profile_photo": upload(content)},
    )


def test_photo_the_processor_rejects_is_a_form_error_and_keeps_the_old_photo(
    client, member, media_root
):
    names_before = photo_names(member)
    files_before = stored_files(media_root)

    # 3:1 panorama: a valid image, so the field accepts it, but the
    # thumbnail generator refuses the aspect ratio.
    response = post_photo(client, member, jpeg_bytes(900, 300))

    assert response.status_code == 200
    assert response.context["form"].errors["profile_photo"] == [
        "Image must be reasonably square — no panoramas or skyscrapers."
    ]
    content = response.content.decode()
    assert "Image must be reasonably square" in content
    assert SUCCESS_MESSAGE not in content
    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before


def test_unreadable_photo_is_a_form_error_without_processing_details(
    client, member, media_root
):
    names_before = photo_names(member)
    files_before = stored_files(media_root)
    whole = jpeg_bytes(600, 600)

    # A truncated JPEG still opens, so the field accepts it; decoding fails.
    response = post_photo(client, member, whole[: len(whole) // 2])

    assert response.status_code == 200
    assert response.context["form"].errors["profile_photo"] == [
        "This image could not be processed. Please choose a different photo."
    ]
    content = response.content.decode()
    assert "This image could not be processed." in content
    assert "truncated" not in content
    assert SUCCESS_MESSAGE not in content
    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before


def test_unexpected_processing_error_is_not_turned_into_a_form_error(
    client, member, media_root, monkeypatch
):
    def fail(uploaded_file):
        raise ValueError("internal detail: /srv/app/media")

    monkeypatch.setattr("members.forms.generate_profile_thumbnails", fail)
    names_before = photo_names(member)
    files_before = stored_files(media_root)

    # The test client re-raises what the view lets through (an HTTP 500 in
    # production), so the text never reaches the page.
    with pytest.raises(ValueError, match="internal detail"):
        post_photo(client, member, jpeg_bytes(600, 600))

    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before


def test_post_without_a_file_keeps_the_existing_photo(client, member, media_root):
    names_before = photo_names(member)
    files_before = stored_files(media_root)
    client.force_login(member)

    client.post(reverse("members:member_view", args=[member.pk]), {})

    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before


def test_valid_photo_saves_three_sizes_and_shows_the_success_message(
    client, member, media_root
):
    names_before = photo_names(member)

    response = post_photo(client, member, jpeg_bytes(600, 600))

    assert response.status_code == 302
    assert response.url == reverse("members:member_view", args=[member.pk])
    names_after = photo_names(member)
    assert all(names_after)
    assert set(names_after).isdisjoint(names_before)
    for field in ("profile_photo", "profile_photo_medium", "profile_photo_small"):
        assert Path(getattr(member, field).path).is_relative_to(media_root)
    with Image.open(member.profile_photo_medium.path) as medium:
        assert medium.size == (200, 200)
    with Image.open(member.profile_photo_small.path) as small:
        assert small.size == (64, 64)
    assert SUCCESS_MESSAGE in client.get(response.url).content.decode()


def test_another_member_cannot_replace_the_photo(client, member, media_root):
    other = Member.objects.create_user(
        username="photo_other", password="pw", membership_status="Full Member"
    )
    names_before = photo_names(member)
    files_before = stored_files(media_root)

    response = post_photo(client, member, jpeg_bytes(600, 600), as_user=other)

    assert response.status_code == 200
    assert SUCCESS_MESSAGE not in response.content.decode()
    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before


def test_upload_is_refused_when_site_policy_is_not_direct(
    client, member, site_config, media_root
):
    site_config.member_profile_field_policies["profile_photo"] = "disabled"
    site_config.save()
    names_before = photo_names(member)
    files_before = stored_files(media_root)

    response = post_photo(client, member, jpeg_bytes(600, 600))

    assert response.status_code == 403
    assert photo_names(member) == names_before
    assert stored_files(media_root) == files_before
