"""
Tests for admin photo upload thumbnail generation.

Issue #479: When uploading photos via admin interface, thumbnails should
be generated just like when members upload their own photos.

Issue #1323: the form generates the sizes while it validates and
``MemberAdmin.save_model`` stores them. These tests call ``save_model`` and
the form directly; ``test_admin_photo_form_errors.py`` goes through the
change page.
"""

from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.admin.sites import AdminSite
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from members.admin import CustomMemberChangeForm, MemberAdmin
from members.models import Member


def create_test_image(width=400, height=400, color="red", format="JPEG"):
    """Helper to create a test image in memory."""
    img = Image.new("RGB", (width, height), color=color)
    buffer = BytesIO()
    img.save(buffer, format=format)
    buffer.seek(0)
    buffer.name = "test_photo.jpg"
    return buffer


@pytest.fixture
def member_admin():
    """Create a MemberAdmin instance for testing."""
    site = AdminSite()
    return MemberAdmin(Member, site)


@pytest.fixture
def test_member(db):
    """Create a test member."""
    return Member.objects.create(
        username="testmember",
        email="test@example.com",
        first_name="Test",
        last_name="Member",
    )


def member_admin_form_with_photo():
    """The admin's change form, cut down to the photo field."""

    class PhotoOnlyForm(CustomMemberChangeForm):
        class Meta(CustomMemberChangeForm.Meta):
            fields = ("profile_photo",)

    return PhotoOnlyForm


@pytest.mark.django_db
class TestAdminPhotoUpload:
    """Tests for admin photo upload thumbnail generation."""

    def test_save_model_stores_the_sizes_the_form_generated(
        self, member_admin, test_member
    ):
        """Issue #479: Verify thumbnails are saved when photo uploaded via admin."""
        request = MagicMock()

        mock_original = BytesIO(b"original_data")
        mock_medium = BytesIO(b"medium_data")
        mock_small = BytesIO(b"small_data")
        form = MagicMock()
        form.changed_data = ["profile_photo"]
        form.profile_photo_thumbnails = {
            "original": mock_original,
            "medium": mock_medium,
            "small": mock_small,
        }

        test_image = create_test_image(400, 400)
        test_member.profile_photo = SimpleUploadedFile(
            "test_photo.jpg", test_image.read(), content_type="image/jpeg"
        )

        # Mock the ImageField.save() method to avoid actual file I/O
        with (
            patch.object(test_member.profile_photo, "save") as mock_photo_save,
            patch.object(test_member.profile_photo_medium, "save") as mock_medium_save,
            patch.object(test_member.profile_photo_small, "save") as mock_small_save,
        ):
            member_admin.save_model(request, test_member, form, change=True)

        # profile_photo.save() is called for the processed original and may be
        # called again during obj.save(); check the first call.
        first_call = mock_photo_save.call_args_list[0]
        assert first_call.args == ("test_photo.jpg", mock_original)
        assert first_call.kwargs == {"save": False}
        mock_medium_save.assert_called_once_with(
            "test_photo.jpg", mock_medium, save=False
        )
        mock_small_save.assert_called_once_with(
            "test_photo.jpg", mock_small, save=False
        )

    def test_save_model_stores_no_sizes_when_no_photo_change(
        self, member_admin, test_member
    ):
        """Verify no thumbnails are stored if photo wasn't changed."""
        request = MagicMock()
        form = MagicMock()
        form.changed_data = ["first_name", "last_name"]
        form.profile_photo_thumbnails = None

        with (
            patch.object(test_member.profile_photo_medium, "save") as mock_medium_save,
            patch.object(test_member.profile_photo_small, "save") as mock_small_save,
        ):
            member_admin.save_model(request, test_member, form, change=True)

        mock_medium_save.assert_not_called()
        mock_small_save.assert_not_called()

    def test_save_model_stores_no_sizes_when_photo_cleared(
        self, member_admin, test_member
    ):
        """Verify no thumbnails are stored if photo was cleared (None)."""
        request = MagicMock()
        form = MagicMock()
        form.changed_data = ["profile_photo"]
        form.profile_photo_thumbnails = None
        test_member.profile_photo = None

        with (
            patch.object(test_member.profile_photo_medium, "save") as mock_medium_save,
            patch.object(test_member.profile_photo_small, "save") as mock_small_save,
        ):
            member_admin.save_model(request, test_member, form, change=True)

        mock_medium_save.assert_not_called()
        mock_small_save.assert_not_called()

    def test_form_reports_a_processing_failure_on_the_photo_field(self, test_member):
        """Issue #1323: a rejected photo is a field error, not an exception."""
        form_class = member_admin_form_with_photo()
        test_image = create_test_image(1000, 100)
        form = form_class(
            data={},
            files={
                "profile_photo": SimpleUploadedFile(
                    "wide.jpg", test_image.read(), content_type="image/jpeg"
                )
            },
            instance=test_member,
        )

        assert not form.is_valid()
        assert "reasonably square" in form.errors["profile_photo"][0]
        assert form.profile_photo_thumbnails is None

    def test_form_keeps_the_sizes_of_an_accepted_photo(self, test_member):
        form_class = member_admin_form_with_photo()
        test_image = create_test_image(400, 400)
        form = form_class(
            data={},
            files={
                "profile_photo": SimpleUploadedFile(
                    "ok.jpg", test_image.read(), content_type="image/jpeg"
                )
            },
            instance=test_member,
        )

        form.is_valid()

        assert "profile_photo" not in form.errors
        assert set(form.profile_photo_thumbnails or ()) == {
            "original",
            "medium",
            "small",
        }
