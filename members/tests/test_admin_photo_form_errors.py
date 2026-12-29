"""A profile photo the processor rejects is a form error on the member admin
change page, not an unhandled exception (issue #1323)."""

from io import BytesIO
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.fields.files import FieldFile
from django.urls import reverse
from PIL import Image

from members.models import Member
from members.utils.image_processing import InvalidImageError


def jpeg(width, height, name="photo.jpg"):
    buffer = BytesIO()
    Image.new("RGB", (width, height), color="red").save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


@pytest.fixture
def media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    }
    return tmp_path


@pytest.fixture
def admin_user(db):
    return Member.objects.create_superuser(
        username="admin_1323", email="admin_1323@example.org", password="x"
    )


@pytest.fixture
def member(db):
    return Member.objects.create(
        username="member_1323",
        email="member_1323@example.org",
        first_name="Pat",
        last_name="Member",
        membership_status="Full Member",
    )


def post_change_page(client, member, photo, **extra):
    """Submit the member's admin change page as loaded, with ``photo`` added."""
    url = reverse("admin:members_member_change", args=[member.pk])
    page = client.get(url)
    assert page.status_code == 200
    data = {}
    forms_on_page = [page.context["adminform"].form]
    for inline in page.context["inline_admin_formsets"]:
        forms_on_page.append(inline.formset.management_form)
        forms_on_page.extend(inline.formset.forms)
    for form in forms_on_page:
        for bound_field in form:
            value = bound_field.value()
            if value is None or value is False or isinstance(value, FieldFile):
                continue
            if value is True:
                value = "on"
            widget = bound_field.field.widget
            if hasattr(widget, "decompress"):
                # A split date-and-time widget posts one value per part.
                if not isinstance(value, (list, tuple)):
                    value = widget.decompress(value)
                for index, part in enumerate(value):
                    if part is not None:
                        data[f"{bound_field.html_name}_{index}"] = part
                continue
            data[bound_field.html_name] = value
    if photo is not None:
        data["profile_photo"] = photo
    data.update(extra)
    return client.post(url, data)


def photo_errors(response):
    return response.context["adminform"].form.errors.get("profile_photo")


@pytest.mark.django_db
def test_accepted_photo_is_saved_in_three_sizes(client, admin_user, member, media):
    client.force_login(admin_user)

    response = post_change_page(client, member, jpeg(400, 400))

    assert response.status_code == 302
    member.refresh_from_db()
    assert member.profile_photo and member.profile_photo_medium
    assert member.profile_photo_small
    with Image.open(member.profile_photo_medium.path) as medium:
        assert medium.size == (200, 200)
    with Image.open(member.profile_photo_small.path) as small:
        assert small.size == (64, 64)


@pytest.mark.django_db
def test_photo_with_a_rejected_shape_is_a_field_error(
    client, admin_user, member, media
):
    client.force_login(admin_user)

    response = post_change_page(client, member, jpeg(1000, 100))

    assert response.status_code == 200
    errors = photo_errors(response)
    assert errors and "reasonably square" in errors[0]
    member.refresh_from_db()
    assert not member.profile_photo
    assert not member.profile_photo_medium
    assert not member.profile_photo_small


@pytest.mark.django_db
def test_undecodable_photo_error_leaves_out_the_library_text(
    client, admin_user, member, media
):
    client.force_login(admin_user)

    with patch(
        "members.forms.generate_profile_thumbnails",
        side_effect=InvalidImageError("broken data stream when reading image file"),
    ):
        response = post_change_page(client, member, jpeg(400, 400))

    assert response.status_code == 200
    assert photo_errors(response) == [
        "This image could not be processed. Please choose a different photo."
    ]
    assert "broken data stream" not in response.content.decode()
    member.refresh_from_db()
    assert not member.profile_photo


@pytest.mark.django_db
def test_rejected_photo_keeps_the_photo_the_member_had(
    client, admin_user, member, media
):
    client.force_login(admin_user)
    assert post_change_page(client, member, jpeg(400, 400)).status_code == 302
    member.refresh_from_db()
    before = (
        member.profile_photo.name,
        member.profile_photo_medium.name,
        member.profile_photo_small.name,
    )

    response = post_change_page(client, member, jpeg(1000, 100, name="wide.jpg"))

    assert response.status_code == 200
    member.refresh_from_db()
    assert (
        member.profile_photo.name,
        member.profile_photo_medium.name,
        member.profile_photo_small.name,
    ) == before


@pytest.mark.django_db
def test_storage_failure_is_not_reported_as_a_photo_problem(
    client, admin_user, member, media
):
    client.force_login(admin_user)

    with patch(
        "django.core.files.storage.FileSystemStorage.save",
        side_effect=ValueError("storage is unavailable"),
    ):
        with pytest.raises(ValueError, match="storage is unavailable"):
            post_change_page(client, member, jpeg(400, 400))


@pytest.mark.django_db
def test_unexpected_processing_error_is_not_turned_into_a_form_error(
    client, admin_user, member, media
):
    client.force_login(admin_user)

    with patch(
        "members.forms.generate_profile_thumbnails",
        side_effect=MemoryError("out of memory"),
    ):
        with pytest.raises(MemoryError):
            post_change_page(client, member, jpeg(400, 400))


@pytest.mark.django_db
def test_member_manager_gets_the_same_field_error(client, member, media):
    """A non-superuser's form is built with exclusions; it is checked too."""
    manager = Member.objects.create_user(
        username="manager_1323",
        password="x",
        membership_status="Full Member",
        member_manager=True,
        is_staff=True,
    )
    manager.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="members", codename="change_member"
        )
    )
    client.force_login(manager)

    response = post_change_page(client, member, jpeg(1000, 100))

    assert response.status_code == 200
    assert "reasonably square" in photo_errors(response)[0]
    member.refresh_from_db()
    assert not member.profile_photo

    assert post_change_page(client, member, jpeg(400, 400)).status_code == 302
    member.refresh_from_db()
    assert member.profile_photo and member.profile_photo_small


@pytest.mark.django_db
def test_clearing_the_photo_is_not_treated_as_an_upload(
    client, admin_user, member, media
):
    client.force_login(admin_user)
    assert post_change_page(client, member, jpeg(400, 400)).status_code == 302

    with patch("members.forms.generate_profile_thumbnails") as generate:
        response = post_change_page(
            client, member, None, **{"profile_photo-clear": "on"}
        )

    assert response.status_code == 302
    generate.assert_not_called()
    member.refresh_from_db()
    assert not member.profile_photo
