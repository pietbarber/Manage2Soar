"""Tests for vCard generation: phone ordering, club identity fields, photo."""

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import qrcode
from django.core.files.base import ContentFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from members.models import Member
from members.utils.image_processing import THUMBNAIL_MEDIUM
from members.utils.membership import clear_active_membership_statuses_cache
from members.utils.vcard_tools import generate_vcard, generate_vcard_qr
from siteconfig.models import MembershipStatus, SiteConfiguration


def _member_double(**overrides):
    member = SimpleNamespace(
        first_name="Test",
        last_name="Member",
        id=42,
        email="test@example.com",
        phone="555-0100",
        mobile_phone="555-0101",
        glider_rating="student",
        membership_status="Full Member",
        address="1 Main St",
        city="Lancaster",
        state_code="CA",
        state_freeform="",
        zip_code="93534",
        country="US",
    )
    for key, value in overrides.items():
        setattr(member, key, value)
    return member


def _club_config(**overrides):
    config = SimpleNamespace(
        club_name="Skyline Soaring Club",
        club_abbreviation="SSC",
        canonical_url="https://club.example",
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _decoded_photo_bytes(vcard):
    """Unfold the PHOTO property lines and return the decoded image bytes."""
    lines = vcard.split("\r\n")
    photo_idx = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("PHOTO;ENCODING=b;TYPE=JPEG:")
    )
    encoded = lines[photo_idx].split(":", 1)[1]
    next_idx = photo_idx + 1
    while next_idx < len(lines) and lines[next_idx].startswith(" "):
        encoded += lines[next_idx][1:]
        next_idx += 1
    return base64.b64decode(encoded)


def test_vcard_lists_mobile_phone_before_home_phone():
    vcard = generate_vcard(_member_double())

    assert vcard.index("TEL;TYPE=pref,cell,voice:") < vcard.index(
        "TEL;TYPE=home,voice:"
    )
    assert "TEL;TYPE=pref,cell,voice:555-0101" in vcard
    assert "TEL;TYPE=home,voice:555-0100" in vcard


def test_vcard_mobile_marked_as_preferred():
    # Issue #1174: mobile is the club's preferred contact number.
    vcard = generate_vcard(_member_double())

    assert "TEL;TYPE=pref,cell,voice:555-0101" in vcard
    # The home line must not claim preference.
    assert "TEL;TYPE=home,voice:555-0100" in vcard
    assert "pref" not in vcard.split("TEL;TYPE=home,voice:")[1].split("\r\n")[0]


def test_vcard_home_phone_only_when_mobile_absent():
    vcard = generate_vcard(_member_double(mobile_phone=""))

    assert "TEL;TYPE=home,voice:555-0100" in vcard
    assert "TEL;TYPE=pref,cell,voice:" not in vcard
    assert "pref" not in vcard


def test_vcard_includes_club_identity_fields():
    vcard = generate_vcard(_member_double(), site_config=_club_config())

    assert "ORG:Skyline Soaring Club" in vcard
    assert "CATEGORIES:SSC" in vcard
    assert "NOTE:Full Member at Skyline Soaring Club" in vcard
    assert "URL:https://club.example/members/42/view/" in vcard


def test_vcard_categories_fall_back_to_club_name_without_abbreviation():
    vcard = generate_vcard(
        _member_double(), site_config=_club_config(club_abbreviation="")
    )

    assert "CATEGORIES:Skyline Soaring Club" in vcard


def test_vcard_omits_club_fields_without_site_config():
    vcard = generate_vcard(_member_double())

    for prefix in ("ORG:", "TITLE:", "CATEGORIES:", "URL:"):
        assert prefix not in vcard
    assert "PHOTO" not in vcard


def test_vcard_note_uses_plain_membership_when_status_missing():
    vcard = generate_vcard(
        _member_double(membership_status=""), site_config=_club_config()
    )

    assert "NOTE:Member of Skyline Soaring Club" in vcard


def test_vcard_title_uses_public_roles_and_club_overrides():
    member = _member_double(
        instructor=True,
        towpilot=True,
        rostermeister=True,
        safety_officer=True,
    )

    vcard = generate_vcard(
        member, site_config=_club_config(instructor_title="Lead Trainer")
    )

    assert "TITLE:Tow Pilot\\, Lead Trainer" in vcard
    assert "Rostermeister" not in vcard
    assert "Safety Officer" not in vcard


def test_vcard_title_absent_when_member_has_no_public_roles():
    vcard = generate_vcard(_member_double(), site_config=_club_config())

    assert "TITLE:" not in vcard


def test_redacted_vcard_keeps_club_fields_and_redaction_note():
    vcard = generate_vcard(
        _member_double(),
        site_config=_club_config(),
        contact_visibility={"email": False, "phone": False, "address": False},
    )

    assert "EMAIL;TYPE=" not in vcard
    assert "TEL;TYPE=" not in vcard
    assert "ADR;TYPE=HOME:" not in vcard
    assert "NOTE: Contact information redacted" in vcard
    assert "ORG:Skyline Soaring Club" in vcard


@pytest.mark.django_db
def test_vcard_download_includes_photo_with_folded_lines():
    member = Member.objects.create_user(username="photo_member")
    image = Image.new("RGB", (20, 20), (200, 30, 30))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    member.profile_photo_medium.save(
        "test-photo.jpg", ContentFile(buffer.getvalue()), save=True
    )

    vcard = generate_vcard(member)
    lines = vcard.split("\r\n")

    photo_lines = [
        line for line in lines if line.startswith("PHOTO;ENCODING=b;TYPE=JPEG:")
    ]
    assert len(photo_lines) == 1
    assert _decoded_photo_bytes(vcard).startswith(b"\xff\xd8")
    for line in lines:
        assert len(line.encode("ascii")) <= 75, f"line too long: {line[:40]!r}"


@pytest.mark.django_db
def test_vcard_photo_encoding_closes_photo_file():
    member = Member.objects.create_user(username="photo_close_member")
    image = Image.new("RGB", (20, 20), (30, 30, 200))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    member.profile_photo_medium.save(
        "test-photo.jpg", ContentFile(buffer.getvalue()), save=True
    )

    generate_vcard(member)

    photo_file = member.profile_photo_medium.file
    assert photo_file is None or photo_file.closed


@pytest.mark.django_db
def test_vcard_photo_fallback_bounds_full_resolution_original():
    member = Member.objects.create_user(username="photo_fallback_member")
    image = Image.new("RGB", (800, 600), (200, 30, 30))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    member.profile_photo.save(
        "test-photo-full.jpg", ContentFile(buffer.getvalue()), save=True
    )

    decoded = _decoded_photo_bytes(generate_vcard(member))

    with Image.open(BytesIO(decoded)) as photo:
        assert photo.size == (THUMBNAIL_MEDIUM, THUMBNAIL_MEDIUM)


@pytest.mark.django_db
def test_qr_vcard_excludes_photo():
    member = Member.objects.create_user(username="qr_photo_member")
    image = Image.new("RGB", (20, 20), (30, 200, 30))
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    member.profile_photo_medium.save(
        "test-photo.jpg", ContentFile(buffer.getvalue()), save=True
    )
    payload = {}

    class FakeQr:
        def save(self, buffer, format_name):
            buffer.write(b"qr")

    def capture_vcard(value):
        payload["vcard"] = value
        return FakeQr()

    with patch("members.utils.vcard_tools.qrcode.make", side_effect=capture_vcard):
        generate_vcard_qr(member)

    assert "PHOTO" not in payload["vcard"]


def test_qr_vcard_payload_stays_within_capacity():
    member = _member_double(
        first_name="Avery",
        last_name="Rivers",
        email="avery.rivers@example.com",
        phone="555-0100",
        mobile_phone="555-0101",
        glider_rating="commercial",
        instructor=True,
        towpilot=True,
        duty_officer=True,
        membership_status="Full Member",
        address="123 Soaring Lane, Unit 4",
        city="Lancaster",
    )
    payload = {}

    class FakeQr:
        def save(self, buffer, format_name):
            buffer.write(b"qr")

    def capture_vcard(value):
        payload["vcard"] = value
        return FakeQr()

    with patch("members.utils.vcard_tools.qrcode.make", side_effect=capture_vcard):
        generate_vcard_qr(member, site_config=_club_config())

    # QR v40 with medium error correction holds ~2331 bytes of data.
    assert len(payload["vcard"].encode("utf-8")) < 2000


def test_qr_falls_back_when_club_fields_exceed_capacity():
    # A long member address plus long club fields pushes the payload past QR
    # capacity; the real encoder rejects it ...
    member = _member_double(
        address="Soaring Lane " * 150,
    )
    config = _club_config(club_name="Skyline Soaring Club " * 10)

    with pytest.raises(ValueError):
        qrcode.make(
            generate_vcard(
                member,
                site_config=config,
                include_photo=False,
            )
        )

    # ... so the QR falls back to the minimal card (no club fields), which
    # always fits, and the profile page still renders a scannable PNG.
    png = generate_vcard_qr(member, site_config=config)

    assert png.startswith(b"\x89PNG")


@pytest.mark.django_db
def test_member_vcard_download_includes_club_fields():
    MembershipStatus.objects.create(name="VCard Active", is_active=True, sort_order=1)
    clear_active_membership_statuses_cache()
    SiteConfiguration.objects.create(
        club_name="Skyline Soaring Club",
        domain_name="club.example",
        club_abbreviation="SSC",
        canonical_url="https://club.example",
    )
    viewer = Member.objects.create_user(
        username="vcard_club_viewer", membership_status="VCard Active"
    )
    subject = Member.objects.create_user(
        username="vcard_club_subject",
        first_name="Club",
        last_name="Field",
        phone="555-0100",
        mobile_phone="555-0101",
        instructor=True,
        membership_status="VCard Active",
    )
    client = Client()
    client.force_login(viewer)

    response = client.get(reverse("members:member_vcard", args=[subject.id]))

    assert response.status_code == 200
    content = response.content
    assert b"ORG:Skyline Soaring Club" in content
    assert b"TITLE:Instructor" in content
    assert b"CATEGORIES:SSC" in content
    assert b"NOTE:VCard Active at Skyline Soaring Club" in content
    assert b"URL:https://club.example/members/" in content
    assert content.index(b"TEL;TYPE=pref,cell,voice:") < content.index(
        b"TEL;TYPE=home,voice:"
    )
