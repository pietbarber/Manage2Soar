"""Import member accounts from the legacy ``members`` table.

Connects with ``psycopg2`` to ``settings.DATABASES["legacy"]`` and creates or
updates one ``Member`` per legacy row, matched on ``legacy_username``. Status
and rating codes are translated through ``STATUS_MAP`` and ``RATING_MAP``, and
a row whose official title or private notes contain "deceased" gets the
``Deceased`` status. The username is regenerated for each row on each run, so
a re-run can change an existing member's username. Rows are written with
``Member.save()``, so that method's side effects apply.

Before any row is processed, ``check_email_conflicts`` compares the legacy
addresses with one another and with existing accounts and raises
``CommandError`` if it finds conflicts. This happens with and without
``--dry-run``.

``--dry-run`` still connects to the legacy database, reads it and queries
members. It prints one line per row and saves nothing.

Importing this module calls ``logging.basicConfig(level=logging.DEBUG)``.
"""

import logging
import re
from datetime import datetime

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils.timezone import make_aware

from members.email_identity import canonical_email, email_matches
from members.models import Member

logging.basicConfig(level=logging.DEBUG)


logger = logging.getLogger(__name__)

STATUS_MAP = {
    "M": "Full Member",
    "U": "Student Member",
    "Q": "Family Member",
    "F": "Charter Member",
    "H": "Honorary Member",
    "E": "Introductory Member",
    "I": "Inactive",
    "N": "Non-Member",
    "P": "Probationary Member",
    "T": "Transient Member",
    "A": "FAST Member",
    "S": "Service Member",
}

RATING_MAP = {
    "CFIG": "commercial",
    "CPL": "commercial",
    "PPL": "private",
    "S": "student",
    "F": "none",
    "N/A": "none",
}

US_STATE_ABBREVIATIONS = {
    "AL",
    "AK",
    "AZ",
    "AR",
    "CA",
    "CO",
    "CT",
    "DE",
    "FL",
    "GA",
    "HI",
    "ID",
    "IL",
    "IN",
    "IA",
    "KS",
    "KY",
    "LA",
    "ME",
    "MD",
    "MA",
    "MI",
    "MN",
    "MS",
    "MO",
    "MT",
    "NE",
    "NV",
    "NH",
    "NJ",
    "NM",
    "NY",
    "NC",
    "ND",
    "OH",
    "OK",
    "OR",
    "PA",
    "RI",
    "SC",
    "SD",
    "TN",
    "TX",
    "UT",
    "VT",
    "VA",
    "WA",
    "WV",
    "WI",
    "WY",
    "DC",
    "AA",
    "AE",
    "AP",
}


def parse_date(legacy_str):
    if not legacy_str:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y", "%b %d, %Y", "%m/%Y"):
        try:
            return datetime.strptime(legacy_str.strip(), fmt)
        except (ValueError, TypeError):
            # Not a match for this fmt — try next format
            continue
    return None


def sanitize(text):
    if not text:
        return ""
    try:
        cleaned = text.encode("cp1252", errors="ignore").decode(
            "utf-8", errors="ignore"
        )
        return cleaned.replace("\r", "").strip()
    except Exception as e:
        logger.warning(f"Failed to sanitize text: {e}")
        return ""


def extract_nickname(first_name):
    match = re.search(r'"(.*?)"', first_name)
    if match:
        nickname = match.group(1)
        first_name_clean = re.sub(r'".*?"', "", first_name).strip()
        return first_name_clean, nickname
    return first_name, ""


def generate_username(first, last, nickname):
    # Prefer nickname if available
    if nickname:
        first_part = re.sub(r"[^A-Za-z]", "", nickname)
    else:
        first_part = re.sub(r"[^A-Za-z]", "", first)

    last_part = re.sub(r"[^A-Za-z]", "", last)
    base = f"{first_part.lower()}.{last_part.lower()}"
    username = base
    suffix = 1
    while Member.objects.filter(username=username).exists():
        username = f"{base}{suffix}"
        suffix += 1
    return username


def check_email_conflicts(rows):
    """Preflight dry and live imports before any tenant accounts are written."""
    source_handles = {}
    conflicts = []
    for row in rows:
        handle = row["handle"].strip()
        email = sanitize(row.get("email"))
        key = canonical_email(email)
        if not key:
            continue
        previous = source_handles.setdefault(key, handle)
        if previous != handle:
            conflicts.append(
                f"source handles {previous!r} and {handle!r} share {key!r}"
            )
        matches = email_matches(Member.objects.all(), email).exclude(
            legacy_username=handle
        )
        accounts = list(matches.values_list("pk", "username", "legacy_username"))
        if accounts:
            conflicts.append(
                f"source handle {handle!r}, email {key!r}: existing accounts (ID, username, handle) {accounts!r}"
            )
    if conflicts:
        raise CommandError(
            "Email conflicts found; no accounts were written. Resolve conflicts and retry.\n"
            + "\n".join(conflicts)
        )


class Command(BaseCommand):
    help = "Import legacy members from the SQL_ASCII database using psycopg2 via settings.DATABASES['legacy']"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Run without saving changes"
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        self.stdout.write(
            self.style.NOTICE(
                "Connecting to legacy database via settings.DATABASES['legacy']..."
            )
        )

        legacy = settings.DATABASES["legacy"]
        conn = psycopg2.connect(
            dbname=legacy["NAME"],
            user=legacy["USER"],
            password=legacy["PASSWORD"],
            host=legacy.get("HOST", ""),
            port=legacy.get("PORT", ""),
        )
        conn.set_client_encoding("WIN1252")

        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM members")
            columns = (
                [desc.name for desc in cursor.description] if cursor.description else []
            )
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

        conn.close()
        check_email_conflicts(rows)
        imported = 0

        for row in rows:
            handle = row["handle"].strip()
            raw_first = sanitize(row["firstname"]).strip()
            last = sanitize(row["lastname"]).strip()
            first, nickname = extract_nickname(raw_first)

            username = generate_username(first, last, nickname)

            member = Member.objects.filter(legacy_username=handle).first() or Member(
                legacy_username=handle, username=username
            )

            nickname_match = re.search(r'"([^"]+)"', first)
            nickname = nickname_match.group(1) if nickname_match else None
            first_cleaned = re.sub(r'"[^"]+"', "", first).strip()

            # Use the cleaned names for the object
            member.first_name = sanitize(first_cleaned)
            member.nickname = nickname
            member.username = generate_username(first_cleaned, last, nickname)
            member.last_name = last

            member.middle_initial = sanitize(row.get("middleinitial"))
            member.name_suffix = sanitize(row.get("namesuffix"))
            member.email = sanitize(row.get("email"))
            member.mobile_phone = sanitize(row.get("cell_phone"))
            member.phone = sanitize(row.get("phone1"))
            member.address = f"{sanitize(row.get('address1'))} {sanitize(row.get('address2'))}".strip()
            member.city = sanitize(row.get("city"))
            state_raw = sanitize(row.get("state")).upper()
            if state_raw in US_STATE_ABBREVIATIONS:
                member.state_code = state_raw
                member.state_freeform = ""
            else:
                member.state_code = ""
                member.state_freeform = sanitize(row.get("state"))
            member.zip_code = sanitize(row.get("zip"))
            member.emergency_contact = sanitize(row.get("emergency_contact"))
            ssa = row.get("ssa_id")
            member.SSA_member_number = ssa if ssa else None
            official_title = sanitize(row.get("official_title"))
            private_notes = sanitize(row.get("private_notes"))

            # Check if "Deceased" appears in either field
            if (
                "deceased" in official_title.lower()
                or "deceased" in private_notes.lower()
            ):
                member.membership_status = "Deceased"
            else:
                member.membership_status = STATUS_MAP.get(
                    row.get("memberstatus") or "", "Non-Member"
                )

            # Only activate if the member deserves it
            # If this person is inactive, or not a member or
            # pending, or dead, don't let them log into the site.
            # since settings.py entry has AUTH_USER_MODEL = 'members.Member'
            # this is where we set if the user is active or not.
            if member.membership_status not in (
                "Inactive",
                "Non-Member",
                "Pending",
                "Deceased",
            ):
                member.is_active = True
            else:
                member.is_active = False

            member.glider_rating = RATING_MAP.get(row.get("rating") or "", "student")
            member.director = row.get("director")
            member.treasurer = row.get("treasurer")
            member.secretary = row.get("secretary")
            member.webmaster = row.get("webmaster")
            member.instructor = row.get("instructor")
            member.towpilot = row.get("towpilot")
            member.duty_officer = row.get("dutyofficer")
            member.assistant_duty_officer = row.get("ado")
            raw_notes = row.get("private_notes")
            # logger.debug(f"{handle} raw_notes type: {type(raw_notes)} | content: {repr(raw_notes)[:100]}")

            member.public_notes = sanitize(row.get("public_notes"))
            member.private_notes = sanitize(row.get("private_notes"))
            # logger.debug(f"{handle} private_notes length after sanitize: {len(private_notes)}")

            join_date = parse_date(row.get("joindate"))
            if not join_date:
                try:
                    last_updated = row.get("lastupdated")
                    if last_updated is not None:
                        join_date = datetime.fromtimestamp(int(last_updated))
                    else:
                        join_date = datetime(2000, 1, 1)
                except (ValueError, TypeError, OSError):
                    # Invalid timestamp or None value, use default date
                    join_date = datetime(2000, 1, 1)
            member.joined_club = make_aware(join_date)

            deceased_keywords = ["deceased"]
            death_note = f"{row.get('official_title') or ''}{row.get('private_notes') or ''}".lower()

            if any(word in death_note for word in deceased_keywords):
                member.membership_status = "Deceased"

            member.is_active = member.membership_status not in [
                "Inactive",
                "Non-Member",
                "Pending",
                "Deceased",
            ]

            if dry_run:
                self.stdout.write(
                    f"[DRY RUN] Would import: {first} {last} ({username})"
                )
            else:
                member.save()
                self.stdout.write(f"Imported: {first} {last} ({username})")
            imported += 1

        self.stdout.write(
            self.style.SUCCESS(f"Import complete. Total imported: {imported}")
        )
