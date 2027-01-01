"""A profile photo that relies on its EXIF orientation tag is stored upright
(issue #1401)."""

import base64
import re
import struct
from io import BytesIO, StringIO

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from PIL import Image

from members.models import Member
from members.utils.image_processing import generate_profile_thumbnails
from members.utils.vcard_tools import generate_vcard
from siteconfig.models import SiteConfiguration, default_member_profile_field_policies

ORIENTATION = 0x0112

# The picture as it should be seen: portrait, one colour in each corner.
SEEN_SIZE = (300, 400)
CORNERS = {
    "top left": (255, 0, 0),
    "top right": (0, 255, 0),
    "bottom left": (0, 0, 255),
    "bottom right": (255, 255, 0),
}

# For each orientation value, the turn that takes the picture as seen to the
# pixels a camera stores under that value: the reverse of the turn a viewer
# applies. Written out here so the tests do not lean on Pillow's own table.
STORED_AS = {
    1: None,
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_90,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_270,
}


def picture_as_seen(size=SEEN_SIZE):
    width, height = size
    image = Image.new("RGB", size)
    half_w, half_h = width // 2, height // 2
    image.paste(CORNERS["top left"], (0, 0, half_w, half_h))
    image.paste(CORNERS["top right"], (half_w, 0, width, half_h))
    image.paste(CORNERS["bottom left"], (0, half_h, half_w, height))
    image.paste(CORNERS["bottom right"], (half_w, half_h, width, height))
    return image


def photo_bytes(orientation, size=SEEN_SIZE, image_format="JPEG", tagged=True):
    """A file whose pixels are stored as a camera would for ``orientation``."""
    stored = picture_as_seen(size)
    if STORED_AS[orientation] is not None:
        stored = stored.transpose(STORED_AS[orientation])
    options = {}
    if tagged:
        exif = Image.Exif()
        exif[ORIENTATION] = orientation
        options["exif"] = exif
    buffer = BytesIO()
    stored.save(buffer, format=image_format, **options)
    return buffer.getvalue()


def corner_colours(image):
    """The colour a little way in from each corner."""
    width, height = image.size
    x, y = width // 8, height // 8
    return {
        "top left": image.getpixel((x, y)),
        "top right": image.getpixel((width - 1 - x, y)),
        "bottom left": image.getpixel((x, height - 1 - y)),
        "bottom right": image.getpixel((width - 1 - x, height - 1 - y)),
    }


def assert_upright(image):
    """Each corner is close to the colour it has in the picture as seen."""
    for corner, seen in corner_colours(image.convert("RGB")).items():
        expected = CORNERS[corner]
        assert all(
            abs(a - b) < 40 for a, b in zip(seen, expected)
        ), f"{corner}: {seen}, expected about {expected}"


def opened(content_file):
    return Image.open(BytesIO(content_file.read()))


# ---------------------------------------------------------------------------
# generate_profile_thumbnails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("orientation", sorted(STORED_AS))
def test_every_orientation_is_stored_upright(orientation):
    result = generate_profile_thumbnails(BytesIO(photo_bytes(orientation)))

    original = opened(result["original"])
    assert original.size == SEEN_SIZE
    assert_upright(original)
    assert_upright(opened(result["medium"]))
    assert_upright(opened(result["small"]))


@pytest.mark.parametrize("key", ["original", "medium", "small"])
def test_no_orientation_tag_is_left_on_what_is_stored(key):
    """A leftover tag would make a browser turn the upright picture again."""
    result = generate_profile_thumbnails(BytesIO(photo_bytes(6)))

    assert ORIENTATION not in opened(result[key]).getexif()


def test_a_photo_without_the_tag_is_left_as_it_is():
    result = generate_profile_thumbnails(BytesIO(photo_bytes(1, tagged=False)))

    original = opened(result["original"])
    assert original.size == SEEN_SIZE
    assert_upright(original)


def test_a_large_phone_photo_is_turned_and_then_resized():
    """Stored 4000x3000 on its side: comes out 600x800, upright."""
    result = generate_profile_thumbnails(BytesIO(photo_bytes(6, size=(3000, 4000))))

    original = opened(result["original"])
    assert original.size == (600, 800)
    assert_upright(original)


@pytest.mark.parametrize("image_format", ["PNG", "WEBP"])
def test_the_tag_is_honoured_in_other_formats(image_format):
    result = generate_profile_thumbnails(
        BytesIO(photo_bytes(6, image_format=image_format))
    )

    original = opened(result["original"])
    assert original.size == SEEN_SIZE
    assert_upright(original)


# ---------------------------------------------------------------------------
# Damaged metadata: the pixels are sound, so the photo is still accepted
# ---------------------------------------------------------------------------


def exif_block(*entries):
    """A little-endian EXIF block with the given (tag, type, count, value)."""
    directory = struct.pack("<H", len(entries))
    for tag, kind, count, value in entries:
        directory += struct.pack("<HHL4s", tag, kind, count, value)
    return b"Exif\0\0II*\0\x08\0\0\0" + directory + b"\0\0\0\0"


TURN_ME = (ORIENTATION, 3, 1, b"\x06\0\0\0")
SOFTWARE_AS_A_FLOAT = (305, 11, 1, struct.pack("<f", 1.0))
WIDTH_AS_TEXT = (256, 2, 2, b"a\0\0\0")


def photo_with_exif(exif, stored_as=6, **options):
    stored = picture_as_seen().transpose(STORED_AS[stored_as])
    buffer = BytesIO()
    stored.save(buffer, format="JPEG", exif=exif, **options)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "other_tag",
    [SOFTWARE_AS_A_FLOAT, WIDTH_AS_TEXT],
    ids=["software as a float", "width as text"],
)
def test_a_badly_typed_tag_elsewhere_does_not_stop_the_turn(other_tag):
    """Only the orientation tag is read; the others are never re-written."""
    content = photo_with_exif(exif_block(TURN_ME, other_tag))

    original = opened(generate_profile_thumbnails(BytesIO(content))["original"])

    assert original.size == SEEN_SIZE
    assert_upright(original)


def test_a_photo_with_unreadable_metadata_is_accepted_as_it_is(caplog):
    """Nothing says how to turn it, so it is stored the way it came."""
    content = photo_with_exif(b"Exif\0\0garbagegarbage", dpi=(72, 72))

    original = opened(generate_profile_thumbnails(BytesIO(content))["original"])

    assert original.size == (SEEN_SIZE[1], SEEN_SIZE[0])
    assert "Unreadable EXIF data" in caplog.text


def test_an_orientation_given_only_in_xmp_is_not_applied():
    """Browsers act on the EXIF tag alone, so this photo looked right as it
    came and is stored that way."""
    xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf tiff:Orientation="6"/></x:xmpmeta>'
    buffer = BytesIO()
    picture_as_seen().save(buffer, format="JPEG", xmp=xmp)

    original = opened(generate_profile_thumbnails(buffer)["original"])

    assert original.size == SEEN_SIZE
    assert_upright(original)


def test_a_png_that_stores_the_tag_after_the_pixels_is_turned():
    """Pillow only meets that chunk while decoding, so the tag has to be
    read after the pixels are."""
    png = photo_bytes(6, image_format="PNG")
    chunks, position = [], 8
    while position < len(png):
        (length,) = struct.unpack(">I", png[position : position + 4])
        end = position + 12 + length
        chunks.append((png[position + 4 : position + 8], png[position:end]))
        position = end
    assert [name for name, _ in chunks].count(b"eXIf") == 1
    exif_chunk = next(chunk for chunk in chunks if chunk[0] == b"eXIf")
    chunks.remove(exif_chunk)
    chunks.insert(len(chunks) - 1, exif_chunk)
    assert [name for name, _ in chunks][-2:] == [b"eXIf", b"IEND"]
    moved = png[:8] + b"".join(data for _, data in chunks)

    original = opened(generate_profile_thumbnails(BytesIO(moved))["original"])

    assert original.size == SEEN_SIZE
    assert_upright(original)


def test_a_tiff_is_stored_upright():
    """Pillow turns a TIFF by its tag while decoding it; nothing more is
    needed here."""
    result = generate_profile_thumbnails(BytesIO(photo_bytes(6, image_format="TIFF")))

    original = opened(result["original"])
    assert original.size == SEEN_SIZE
    assert_upright(original)


def test_an_orientation_that_is_not_a_whole_number_is_ignored():
    """The tag is defined as a whole number; 6.0 as a float is not a turn."""
    as_a_float = (ORIENTATION, 11, 1, struct.pack("<f", 6.0))
    content = photo_with_exif(exif_block(as_a_float))

    original = opened(generate_profile_thumbnails(BytesIO(content))["original"])

    assert original.size == (SEEN_SIZE[1], SEEN_SIZE[0])


@pytest.mark.parametrize("value", [0, 9])
def test_an_orientation_value_outside_the_eight_is_ignored(value):
    content = photo_with_exif(exif_block((ORIENTATION, 3, 1, bytes([value, 0, 0, 0]))))

    original = opened(generate_profile_thumbnails(BytesIO(content))["original"])

    assert original.size == (SEEN_SIZE[1], SEEN_SIZE[0])


# ---------------------------------------------------------------------------
# The upload page, the generate_photo_thumbnails command and the vCard
# ---------------------------------------------------------------------------


@pytest.fixture
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


@pytest.fixture
def member(db, media_root):
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="testclub.com",
        club_abbreviation="TC",
        member_profile_self_service_enabled=True,
        member_profile_field_policies=default_member_profile_field_policies(),
    )
    return Member.objects.create_user(
        username="sideways", password="pw", membership_status="Full Member"
    )


def test_a_photo_uploaded_from_the_profile_page_is_stored_upright(client, member):
    client.force_login(member)

    client.post(
        reverse("members:member_view", args=[member.pk]),
        {
            "profile_photo": SimpleUploadedFile(
                "phone.jpg", photo_bytes(6), content_type="image/jpeg"
            )
        },
    )

    member.refresh_from_db()
    for field in ("profile_photo", "profile_photo_medium", "profile_photo_small"):
        with Image.open(getattr(member, field).path) as stored:
            assert_upright(stored)


@pytest.mark.parametrize("orientation", [1, 6, 8])
def test_the_thumbnail_command_turns_a_stored_photo_that_relies_on_the_tag(
    member, orientation
):
    """A photo stored with its tag shows upright in a browser; its thumbnails,
    saved without the tag, have to be upright in their pixels."""
    as_stored = photo_bytes(orientation)
    member.profile_photo.save("old.jpg", ContentFile(as_stored), save=True)

    call_command("generate_photo_thumbnails", stdout=StringIO())

    member.refresh_from_db()
    for field in ("profile_photo_medium", "profile_photo_small"):
        with Image.open(getattr(member, field).path) as stored:
            assert_upright(stored)
    with open(member.profile_photo.path, "rb") as untouched:
        assert untouched.read() == as_stored


def test_the_vcard_photo_made_from_the_original_is_upright(member):
    """With no thumbnail the vCard uses the stored photo, tag and all."""
    member.profile_photo.save("old.jpg", ContentFile(photo_bytes(6)), save=True)

    vcard = generate_vcard(member).replace("\r\n ", "")

    photo = re.search(r"PHOTO;ENCODING=b;TYPE=JPEG:(\S+)", vcard)
    assert photo is not None
    assert_upright(Image.open(BytesIO(base64.b64decode(photo.group(1)))))
