"""
Tests for profile photo thumbnail generation.

Tests the image processing utilities for creating square thumbnails
from profile photos in various aspect ratios and sizes.
"""

from io import BytesIO

import pytest
from PIL import Image

from members.utils.image_processing import (
    THUMBNAIL_MEDIUM,
    THUMBNAIL_SMALL,
    create_square_thumbnail,
    generate_profile_thumbnails,
)


def create_test_image(width, height, color="red", format="JPEG"):
    """Helper to create a test image in memory."""
    img = Image.new("RGB", (width, height), color=color)
    buffer = BytesIO()
    img.save(buffer, format=format)
    buffer.seek(0)
    buffer.name = "test_image.jpg"
    return buffer


class TestCreateSquareThumbnail:
    """Tests for create_square_thumbnail function."""

    def test_square_image_returns_correct_size(self):
        """Square images should resize without cropping."""
        img = Image.new("RGB", (400, 400), color="blue")
        result = create_square_thumbnail(img, 64)

        assert result.size == (64, 64)

    def test_landscape_image_crops_sides(self):
        """Landscape images should crop sides to create square."""
        img = Image.new("RGB", (800, 400), color="green")
        result = create_square_thumbnail(img, 100)

        assert result.size == (100, 100)

    def test_portrait_image_crops_top_bottom(self):
        """Portrait images should crop top/bottom to create square."""
        img = Image.new("RGB", (400, 800), color="yellow")
        result = create_square_thumbnail(img, 100)

        assert result.size == (100, 100)

    def test_small_thumbnail_size(self):
        """Should create 64x64 thumbnails for navbar use."""
        img = Image.new("RGB", (500, 500), color="red")
        result = create_square_thumbnail(img, THUMBNAIL_SMALL)

        assert result.size == (64, 64)

    def test_medium_thumbnail_size(self):
        """Should create 200x200 thumbnails for profile view use."""
        img = Image.new("RGB", (500, 500), color="red")
        result = create_square_thumbnail(img, THUMBNAIL_MEDIUM)

        assert result.size == (200, 200)


class TestGenerateProfileThumbnails:
    """Tests for generate_profile_thumbnails function."""

    def test_generates_all_three_sizes(self):
        """Should generate original, medium, and small versions."""
        uploaded = create_test_image(600, 600)
        result = generate_profile_thumbnails(uploaded)

        assert "original" in result
        assert "medium" in result
        assert "small" in result

    def test_original_maintains_aspect_ratio(self):
        """Original should resize but maintain aspect ratio."""
        uploaded = create_test_image(600, 400)
        result = generate_profile_thumbnails(uploaded)

        # Original should be resized but maintain aspect ratio
        original_img = Image.open(result["original"])
        assert original_img.size[0] <= 800
        assert original_img.size[1] <= 800

    def test_medium_is_200x200(self):
        """Medium thumbnail should be exactly 200x200."""
        uploaded = create_test_image(600, 600)
        result = generate_profile_thumbnails(uploaded)

        medium_img = Image.open(result["medium"])
        assert medium_img.size == (200, 200)

    def test_small_is_64x64(self):
        """Small thumbnail should be exactly 64x64."""
        uploaded = create_test_image(600, 600)
        result = generate_profile_thumbnails(uploaded)

        small_img = Image.open(result["small"])
        assert small_img.size == (64, 64)

    def test_rejects_panorama_aspect_ratio(self):
        """Should reject images that are too wide (panoramas)."""
        # 3:1 aspect ratio should be rejected (MAX_ASPECT_RATIO is 2.0)
        uploaded = create_test_image(900, 300)

        with pytest.raises(ValueError) as exc_info:
            generate_profile_thumbnails(uploaded)

        assert "reasonably square" in str(exc_info.value).lower()

    def test_rejects_skyscraper_aspect_ratio(self):
        """Should reject images that are too tall (skyscrapers)."""
        # 1:3 aspect ratio should be rejected (MIN_ASPECT_RATIO is 0.5)
        uploaded = create_test_image(300, 900)

        with pytest.raises(ValueError) as exc_info:
            generate_profile_thumbnails(uploaded)

        assert "reasonably square" in str(exc_info.value).lower()

    def test_accepts_valid_aspect_ratios(self):
        """Should accept images within valid aspect ratio range."""
        # 1.5:1 is within range
        uploaded = create_test_image(600, 400)
        result = generate_profile_thumbnails(uploaded)

        assert "original" in result

    def test_converts_png_to_jpeg(self):
        """Should convert PNG uploads to JPEG for consistency."""
        # Create a PNG image
        img = Image.new("RGB", (400, 400), color="blue")
        buffer = BytesIO()
        img.save(buffer, format="PNG")
        buffer.seek(0)
        buffer.name = "test_image.png"

        result = generate_profile_thumbnails(buffer)

        # All outputs should be valid JPEG images
        for key in ["original", "medium", "small"]:
            result_img = Image.open(result[key])
            assert result_img.format == "JPEG"

    def test_rejects_invalid_file(self):
        """Should raise ValueError for non-image files."""
        buffer = BytesIO(b"not an image file")
        buffer.name = "fake.jpg"

        with pytest.raises(ValueError) as exc_info:
            generate_profile_thumbnails(buffer)

        assert "invalid image" in str(exc_info.value).lower()

    def test_undecodable_file_raises_invalid_image_error(self):
        """The error is a ValueError subclass, which MemberAdmin relies on."""
        from members.utils.image_processing import InvalidImageError

        buffer = BytesIO(b"not an image file")
        buffer.name = "fake.jpg"

        with pytest.raises(InvalidImageError) as exc_info:
            generate_profile_thumbnails(buffer)

        assert isinstance(exc_info.value, ValueError)

    def test_aspect_ratio_raises_image_rejected_error(self):
        """The aspect-ratio rule has its own ValueError subclass."""
        from members.utils.image_processing import ImageRejectedError

        with pytest.raises(ImageRejectedError) as exc_info:
            generate_profile_thumbnails(create_test_image(900, 300))

        assert isinstance(exc_info.value, ValueError)

    @pytest.mark.parametrize(
        "error",
        [TypeError, IndexError, RuntimeError, OverflowError, NotImplementedError],
    )
    def test_decoder_errors_pillow_uses_for_malformed_files_are_invalid_image(
        self, monkeypatch, error
    ):
        """Pillow raises these while decoding some malformed files, such as
        a TIFF whose strip offset has the wrong type or a corrupt AVIF
        (``RuntimeError``)."""
        from members.utils.image_processing import InvalidImageError

        def fail(self, *args, **kwargs):
            raise error("malformed data")

        monkeypatch.setattr(Image.Image, "convert", fail)

        with pytest.raises(InvalidImageError):
            generate_profile_thumbnails(create_test_image(400, 400))

    def test_error_unrelated_to_the_image_data_is_not_reported_as_invalid_image(
        self, monkeypatch
    ):
        """A bug or resource failure while decoding must surface as itself."""

        def fail(self, *args, **kwargs):
            raise AttributeError("unexpected bug")

        monkeypatch.setattr(Image.Image, "convert", fail)

        with pytest.raises(AttributeError, match="unexpected bug"):
            generate_profile_thumbnails(create_test_image(400, 400))

    def test_storage_error_while_decoding_is_not_reported_as_invalid_image(
        self, monkeypatch
    ):
        """An OSError that names an operating-system error (here a failed
        read) is an infrastructure fault, not a bad upload."""
        import errno

        def fail(self, *args, **kwargs):
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(Image.Image, "convert", fail)

        with pytest.raises(OSError) as exc_info:
            generate_profile_thumbnails(create_test_image(400, 400))

        assert exc_info.value.errno == errno.EIO
        assert not isinstance(exc_info.value, ValueError)

    def test_invalid_offset_inside_the_image_is_still_an_invalid_image(
        self, monkeypatch
    ):
        """A corrupt offset in an image held in a temporary file makes the
        decoder's seek fail with EINVAL. That is bad image data."""
        import errno

        from members.utils.image_processing import InvalidImageError

        def fail(self, *args, **kwargs):
            raise OSError(errno.EINVAL, "Invalid argument")

        monkeypatch.setattr(Image.Image, "convert", fail)

        with pytest.raises(InvalidImageError):
            generate_profile_thumbnails(create_test_image(400, 400))

    def test_recursion_error_is_not_reported_as_invalid_image(self, monkeypatch):
        """RecursionError is a RuntimeError, but not one about the image."""

        def fail(self, *args, **kwargs):
            raise RecursionError("maximum recursion depth exceeded")

        monkeypatch.setattr(Image.Image, "convert", fail)

        with pytest.raises(RecursionError):
            generate_profile_thumbnails(create_test_image(400, 400))

    def test_failed_seek_is_not_reported_as_invalid_image(self):
        """Rewinding the upload is not decoding; its failure is not about
        the image, with or without an errno."""

        class Unseekable(BytesIO):
            def seek(self, *args, **kwargs):
                raise OSError("underlying stream is gone")

        with pytest.raises(OSError, match="underlying stream is gone") as exc_info:
            generate_profile_thumbnails(Unseekable(b"irrelevant"))

        assert not isinstance(exc_info.value, ValueError)

    def test_truncated_jpeg_is_still_an_invalid_image(self):
        """Pillow's own OSError for a truncated file carries no errno."""
        from members.utils.image_processing import InvalidImageError

        whole = create_test_image(600, 600).getvalue()

        with pytest.raises(InvalidImageError) as exc_info:
            generate_profile_thumbnails(BytesIO(whole[: len(whole) // 2]))

        assert isinstance(exc_info.value.__cause__, OSError)
        assert exc_info.value.__cause__.errno is None

    def test_handles_file_seek(self):
        """Should handle files that have already been read."""
        uploaded = create_test_image(400, 400)
        # Read the file to move cursor to end
        uploaded.read()
        # Function should seek back to beginning
        result = generate_profile_thumbnails(uploaded)

        assert "original" in result
