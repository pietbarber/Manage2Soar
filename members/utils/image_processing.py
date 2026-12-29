"""Profile photo resizing and thumbnail generation with Pillow.

``generate_profile_thumbnails`` returns JPEG ``ContentFile`` objects for a
resized original and medium and small square thumbnails. It raises
``InvalidImageError`` for a file it cannot open or decode and
``ImageRejectedError`` for an aspect ratio outside the allowed range; both
are ``ValueError`` subclasses.
``members.forms.process_profile_photo_upload``, which the member photo form
and the admin change form call from ``clean_profile_photo``, turns those into
a ``ValidationError`` and replaces the ``InvalidImageError`` text with a fixed
message.

``create_square_thumbnail`` and the thumbnail sizes are also used by
``members.utils.vcard_tools`` and the ``generate_photo_thumbnails`` command,
which also use ``upright``.
``resize_and_crop_profile_photo`` keeps the source format and, despite its
name, resizes without cropping.
"""

import errno
import logging
import struct
from io import BytesIO

from django.core.files.base import ContentFile
from PIL import Image

logger = logging.getLogger(__name__)

# Configurable settings for original/large image
MAX_WIDTH = 800
MAX_HEIGHT = 800
MIN_ASPECT_RATIO = 0.5  # Tallest allowed is 2:1 (portrait)
MAX_ASPECT_RATIO = 2.0  # Widest allowed is 2:1 (landscape)

# Thumbnail sizes - square crop for consistent display
THUMBNAIL_SMALL = 64  # For navbar, small bubbles
THUMBNAIL_MEDIUM = 200  # For member profile view, cards


# What Pillow raises for image data it cannot open or decode. TypeError,
# IndexError, OverflowError and RuntimeError are here because its decoders
# raise them for some malformed files (a TIFF whose strip offset has the
# wrong type or is out of range, a corrupt AVIF). Other errors raised while
# decoding, such as memory exhaustion, are left to propagate, and so are the
# two exceptions in _is_not_about_the_image.
IMAGE_DATA_ERRORS = (
    OSError,  # includes UnidentifiedImageError and truncated files
    SyntaxError,
    ValueError,
    TypeError,
    IndexError,
    OverflowError,
    RuntimeError,  # includes NotImplementedError
    EOFError,
    struct.error,
    Image.DecompressionBombError,
)


def _is_not_about_the_image(error):
    """Whether an error caught as ``IMAGE_DATA_ERRORS`` should propagate.

    Two kinds do. A ``RecursionError`` is a ``RuntimeError`` but a fault in
    the program. An ``OSError`` that carries an ``errno`` came from the
    operating system (``EIO`` from a failed read of the temporary upload,
    for example); Pillow's own errors for an unidentified or truncated file
    carry none. ``EINVAL`` is the exception: a corrupt offset inside an image
    held in a temporary file makes the decoder's seek fail with it, so that
    one is bad image data.
    """
    if isinstance(error, RecursionError):
        return True
    return isinstance(error, OSError) and error.errno not in (None, errno.EINVAL)


class InvalidImageError(ValueError):
    """The file could not be opened or decoded as an image.

    Its message carries the imaging library's own error text, which is not
    written for display to the person who uploaded the file; callers decide
    whether to show it.
    """


class ImageRejectedError(ValueError):
    """The image breaks a rule for profile photos, such as the aspect ratio.

    Its message is written for the person who uploaded the file.
    """


# The turn that shows an image upright, for each value of the EXIF
# orientation tag that calls for one. 1 means upright already.
_ORIENTATION_TAG = 0x0112
_UPRIGHT_TURNS = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def upright(image):
    """Return ``image`` turned the way its EXIF orientation tag says to show it.

    A phone held upright usually stores the picture on its side and records
    the turn in that tag. Everything here re-saves the pixels without the
    tag, so the turn has to be applied first or the photo is stored sideways
    with nothing left for a browser to correct it by (issue #1401).

    ``image`` itself is returned when there is no EXIF tag, when its value is
    not one of the turns above, and when the EXIF data cannot be read: a
    photo whose pixels are sound is not refused over damaged metadata, it is
    just not turned. That is why this reads the one tag and does not call
    ``ImageOps.exif_transpose``, which re-writes every other tag as well and
    raises on some it cannot write. That function also falls back to an
    orientation in XMP metadata, which browsers do not act on; turning by it
    would store a photo differently from how it looked before the upload.

    The pixels are decoded first, outside that tolerance, so a file that
    cannot be decoded still raises here. Decoding first also finds the tag
    of a PNG that stores it after the pixels. A TIFF is not turned here:
    Pillow turns it while decoding, and does not put its tag in
    ``info["exif"]``.
    """
    image.load()
    data = image.info.get("exif")
    if not data:
        return image
    try:
        exif = Image.Exif()
        exif.load(data)
        orientation = exif.get(_ORIENTATION_TAG)
    except MemoryError:
        raise
    except Exception as error:
        if _is_not_about_the_image(error):
            raise
        logger.warning(
            "Unreadable EXIF data (%s); profile photo not turned",
            type(error).__name__,
        )
        return image
    turn = _UPRIGHT_TURNS.get(orientation) if isinstance(orientation, int) else None
    return image.transpose(turn) if turn is not None else image


def resize_and_crop_profile_photo(uploaded_file):
    """
    Resizes and checks aspect ratio of uploaded profile photo.
    Returns a ContentFile ready to be saved, or raises ValueError.
    """
    try:
        img = Image.open(uploaded_file)
        img_format = img.format or "JPEG"  # Default to JPEG if format missing
        img = img.convert("RGB")  # Always save in RGB for JPEG/PNG safety
    except Exception as e:
        raise ValueError(f"Invalid image file: {e}")

    # Check aspect ratio
    width, height = img.size
    aspect_ratio = width / height
    if not (MIN_ASPECT_RATIO <= aspect_ratio <= MAX_ASPECT_RATIO):
        raise ValueError(
            "Image must be reasonably square — no panoramas or skyscrapers."
        )

    # Resize image if necessary
    if width > MAX_WIDTH or height > MAX_HEIGHT:
        img.thumbnail((MAX_WIDTH, MAX_HEIGHT), Image.Resampling.LANCZOS)

    # Save to memory buffer
    buffer = BytesIO()
    img.save(buffer, format=img_format, quality=85, optimize=True)
    return ContentFile(buffer.getvalue())


def create_square_thumbnail(image, size):
    """
    Create a square thumbnail from an image by center-cropping then resizing.

    This ensures thumbnails are always square and properly sized for
    consistent display in member bubbles and lists.

    Args:
        image: PIL Image object
        size: Target size in pixels (will be size x size)

    Returns:
        PIL Image object (square, sized to `size x size`)
    """
    width, height = image.size

    # Determine the size of the square crop (centered)
    if width > height:
        # Landscape: crop sides
        left = (width - height) // 2
        top = 0
        right = left + height
        bottom = height
    else:
        # Portrait or square: crop top/bottom
        left = 0
        top = (height - width) // 2
        right = width
        bottom = top + width

    # Crop to square
    cropped = image.crop((left, top, right, bottom))

    # Resize to target size with high-quality resampling
    thumbnail = cropped.resize((size, size), Image.Resampling.LANCZOS)

    return thumbnail


def generate_profile_thumbnails(uploaded_file):
    """
    Generate all required profile photo sizes from an uploaded image.

    The image is first turned upright by its EXIF orientation tag (see
    ``upright``); the aspect-ratio rule applies to the upright image.

    Creates three versions:
    - Original/Large: Max 800x800, maintains aspect ratio
    - Medium: 200x200 square thumbnail for profile views
    - Small: 64x64 square thumbnail for navbar/lists

    Args:
        uploaded_file: File-like object containing the uploaded image

    Returns:
        dict with keys 'original', 'medium', 'small', each containing
        a ContentFile ready to be saved to an ImageField

    Raises:
        InvalidImageError: If the file cannot be opened or decoded as an image
        ImageRejectedError: If the aspect ratio is outside the allowed range

    Both are ``ValueError`` subclasses. Any other error is not caught here,
    including an ``OSError`` from rewinding the file and one that reports an
    operating-system failure such as a failed read (see
    ``_is_not_about_the_image``), which is a storage fault and not a bad
    image.
    """
    # Seek to beginning in case file was already read. A failure here is not
    # about the image data, so it is outside the decoder's error handling.
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    try:
        img = upright(Image.open(uploaded_file))
        # Always convert to RGB and save as JPEG for consistency
        img = img.convert("RGB")
    except IMAGE_DATA_ERRORS as e:
        if _is_not_about_the_image(e):
            raise
        raise InvalidImageError(f"Invalid image file: {e}") from e

    # Check aspect ratio
    width, height = img.size
    aspect_ratio = width / height
    if not (MIN_ASPECT_RATIO <= aspect_ratio <= MAX_ASPECT_RATIO):
        raise ImageRejectedError(
            "Image must be reasonably square — no panoramas or skyscrapers."
        )

    result = {}

    # Create original/large version (maintains aspect ratio)
    original = img.copy()
    if width > MAX_WIDTH or height > MAX_HEIGHT:
        original.thumbnail((MAX_WIDTH, MAX_HEIGHT), Image.Resampling.LANCZOS)

    original_buffer = BytesIO()
    original.save(original_buffer, format="JPEG", quality=85, optimize=True)
    result["original"] = ContentFile(original_buffer.getvalue())

    # Create medium thumbnail (square crop)
    medium = create_square_thumbnail(img, THUMBNAIL_MEDIUM)
    medium_buffer = BytesIO()
    medium.save(medium_buffer, format="JPEG", quality=85, optimize=True)
    result["medium"] = ContentFile(medium_buffer.getvalue())

    # Create small thumbnail (square crop)
    small = create_square_thumbnail(img, THUMBNAIL_SMALL)
    small_buffer = BytesIO()
    small.save(small_buffer, format="JPEG", quality=85, optimize=True)
    result["small"] = ContentFile(small_buffer.getvalue())

    logger.info(
        f"Generated profile thumbnails: original={original.size}, "
        f"medium={THUMBNAIL_MEDIUM}x{THUMBNAIL_MEDIUM}, "
        f"small={THUMBNAIL_SMALL}x{THUMBNAIL_SMALL}"
    )

    return result
