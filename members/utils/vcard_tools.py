"""vCard 3.0 text and QR code generation for member profiles.

``generate_vcard`` leaves out each of e-mail, phone and address whose entry in
``contact_visibility`` is false; ``members.views`` builds that mapping for the
viewer with ``can_view_contact_field``. The glider rating is included when at
least one of the three is visible. The photo is controlled by
``include_photo``, and the club fields (organisation, role titles, categories,
membership status note and profile URL) are added when ``site_config`` is
passed.

``generate_vcard_qr`` omits the photo, and if the payload is too large for a QR
code it retries without the club fields.
"""

import base64
from io import BytesIO

import qrcode
from django.urls import reverse
from PIL import Image

from members.utils.image_processing import (
    THUMBNAIL_MEDIUM,
    create_square_thumbnail,
    upright,
)
from members.utils.roles import get_member_role_metadata
from utils.url_helpers import build_absolute_url, get_canonical_url

# RFC 2426: lines SHOULD NOT be longer than 75 octets, excluding the break.
VCARD_MAX_LINE_OCTETS = 75


def _escape_vcard_text(value):
    """Escape a vCard 3.0 text value, including embedded line breaks."""
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _role_labels(member, site_config):
    """Public club role labels for the member, in metadata order.

    Uses the same curation as the public directory (``render_duties``): only
    roles flagged ``show_in_duties`` and set on the member are included, and
    club-configured title overrides are honored.
    """
    return [
        role["label"]
        for role in get_member_role_metadata(site_config)
        if role.get("show_in_duties") and getattr(member, role["field"], False)
    ]


def _encode_photo_base64(member):
    """Return the member's profile photo as JPEG base64, or None if unusable.

    Prefers the 200x200 medium thumbnail; when only the full-resolution
    original exists (imported photos have no dimension limit), bound it to
    the same square thumbnail size so the vCard stays small. Re-encodes to
    a deterministic JPEG regardless of the stored format.
    """
    photo_field = getattr(member, "profile_photo_medium", None) or getattr(
        member, "profile_photo", None
    )
    if not photo_field:
        return None
    try:
        with photo_field.open("rb") as photo_file, Image.open(photo_file) as image:
            # The original, used when there is no thumbnail, may still rely
            # on its orientation tag.
            photo = upright(image).convert("RGB")
            if max(photo.size) > THUMBNAIL_MEDIUM:
                photo = create_square_thumbnail(photo, THUMBNAIL_MEDIUM)
            buffer = BytesIO()
            photo.save(buffer, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        return None


def _fold_photo_line(photo_b64, prefix="PHOTO;ENCODING=b;TYPE=JPEG:"):
    """Fold a base64 photo into RFC 2426-compliant vCard lines.

    The first line carries the property name and stays within the 75-octet
    limit; continuation lines carry a single leading space (vCard folding).
    """
    first_width = VCARD_MAX_LINE_OCTETS - len(prefix)
    first_chunk = photo_b64[:first_width]
    rest = photo_b64[first_width:]
    lines = [f"{prefix}{first_chunk}"]
    lines.extend(f" {rest[i : i + 74]}" for i in range(0, len(rest), 74))
    return lines


def generate_vcard(
    member,
    include_contact=True,
    contact_visibility=None,
    site_config=None,
    include_photo=True,
):
    """Return a vCard string filtered by per-field contact visibility.

    When ``site_config`` is provided, club identity fields are added: ORG
    (club name), TITLE (public club roles), CATEGORIES (club abbreviation),
    NOTE (membership status) and URL (member profile link). These describe
    the club rather than the member's personal contact data, so they are
    not gated by contact visibility.
    """
    visibility = contact_visibility or {
        "email": include_contact,
        "phone": include_contact,
        "address": include_contact,
    }
    vcard_lines = ["BEGIN:VCARD", "VERSION:3.0"]
    vcard_lines.append(
        f"N:{_escape_vcard_text(member.last_name)};"
        f"{_escape_vcard_text(member.first_name)};;;"
    )
    vcard_lines.append(
        f"FN:{_escape_vcard_text(member.first_name)} "
        f"{_escape_vcard_text(member.last_name)}"
    )

    if site_config is not None:
        club_name = str(getattr(site_config, "club_name", "") or "").strip()
        if club_name:
            vcard_lines.append(f"ORG:{_escape_vcard_text(club_name)}")
        role_labels = _role_labels(member, site_config)
        if role_labels:
            vcard_lines.append(f"TITLE:{_escape_vcard_text(', '.join(role_labels))}")
        categories = str(
            getattr(site_config, "club_abbreviation", "") or club_name
        ).strip()
        if categories:
            vcard_lines.append(f"CATEGORIES:{_escape_vcard_text(categories)}")
        if club_name:
            membership_status = str(
                getattr(member, "membership_status", "") or ""
            ).strip()
            note = (
                f"{membership_status} at {club_name}"
                if membership_status
                else f"Member of {club_name}"
            )
            vcard_lines.append(f"NOTE:{_escape_vcard_text(note)}")
        member_id = getattr(member, "id", None) or getattr(member, "pk", None)
        if member_id:
            profile_url = build_absolute_url(
                reverse("members:member_view", args=[member_id]),
                canonical=get_canonical_url(site_config),
            )
            vcard_lines.append(f"URL:{profile_url}")

    if any(visibility.values()):
        if visibility["email"] and member.email:
            vcard_lines.append(
                f"EMAIL;TYPE=INTERNET,HOME:{_escape_vcard_text(member.email)}"
            )
        if visibility["phone"] and member.mobile_phone:
            vcard_lines.append(
                f"TEL;TYPE=pref,cell,voice:{_escape_vcard_text(member.mobile_phone)}"
            )
        if visibility["phone"] and member.phone:
            vcard_lines.append(
                f"TEL;TYPE=home,voice:{_escape_vcard_text(member.phone)}"
            )
        if member.glider_rating:
            vcard_lines.append(
                f"X-GLIDER-RATING:{_escape_vcard_text(member.glider_rating)}"
            )
        if visibility["address"]:
            address_components = (
                "",
                "",
                member.address,
                member.city,
                member.state_code or member.state_freeform,
                member.zip_code,
                member.country,
            )
            vcard_lines.append(
                "ADR;TYPE=HOME:"
                + ";".join(_escape_vcard_text(value) for value in address_components)
            )
    else:
        vcard_lines.append("NOTE: Contact information redacted")

    if include_photo:
        photo_b64 = _encode_photo_base64(member)
        if photo_b64:
            vcard_lines.extend(_fold_photo_line(photo_b64))

    vcard_lines.append("END:VCARD")
    return "\r\n".join(vcard_lines) + "\r\n"


def generate_vcard_qr(
    member,
    include_contact=True,
    contact_visibility=None,
    site_config=None,
):
    """Generate a PNG vCard QR for a member.

    If include_contact is False, only include the minimal name fields and a
    NOTE that contact information is redacted. This prevents leaking emails,
    phone numbers, or postal addresses in the QR when a member has chosen to
    redact their contact details.

    The profile photo is always omitted from the QR payload: even the
    200x200 thumbnail exceeds QR byte capacity (v40/M ~2.3 KB) once
    base64-encoded, so it is only included in downloaded vCards.

    If the club identity fields push the payload past QR capacity, retry
    without them so the profile page still renders a scannable card.
    """
    vcard = generate_vcard(
        member,
        include_contact,
        contact_visibility,
        site_config=site_config,
        include_photo=False,
    )
    try:
        qr = qrcode.make(vcard)
    except ValueError:
        # qrcode raises ValueError ("Invalid version (was 41, ...)") when the
        # payload exceeds v40 capacity. The minimal card (no club fields) is
        # bounded by model field lengths and always fits.
        vcard = generate_vcard(
            member,
            include_contact,
            contact_visibility,
            site_config=None,
            include_photo=False,
        )
        qr = qrcode.make(vcard)

    buffer = BytesIO()
    # qrcode.make returns a PIL Image; call .save without kwarg name for compatibility
    qr.save(buffer, "PNG")
    return buffer.getvalue()
