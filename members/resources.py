"""django-import-export resources and CSV helpers for member import and export.

``MEMBER_CSV_FIELDS`` is the column list shared by ``MemberResource`` and the
``export_members_csv`` admin action. ``SAFE_MEMBER_CSV_FIELDS`` is the same
list without ``MEMBER_CSV_PRIVILEGE_FIELDS`` and is the field list of
``SafeMemberImportResource``. ``MemberAdmin.get_import_resource_classes``
chooses between the two resources.

On import:

- Usernames are normalized and made unique against a table loaded once in
  ``before_import`` plus the names already reserved by earlier rows of the same
  file. A blank or invalid username on an existing member keeps the stored one.
  Otherwise a missing or taken name is replaced by one built from the first and
  last name, with a numeric suffix when needed.
- A new member with no password gets an unusable password.
- Placeholder SSA numbers and legacy usernames such as ``0`` or ``n/a`` are
  stored as ``NULL``.
- ``emergency_contacts`` and ``contact_visibility`` are JSON columns. When
  ``emergency_contacts`` is in the file, the member's existing contacts are
  deleted and replaced with ``bulk_create``. A column left out of the file
  leaves the stored values alone.
"""

import json
import re
from collections import defaultdict

from django.core.exceptions import ValidationError
from import_export import fields, resources
from import_export.results import RowResult

from .models import EmergencyContact, Member

# Shared safe member CSV schema used by both import-export resource and
# custom admin CSV action to avoid schema drift across export paths.
MEMBER_CSV_FIELDS = (
    "id",
    "username",
    "first_name",
    "middle_initial",
    "last_name",
    "name_suffix",
    "nickname",
    "email",
    "phone",
    "mobile_phone",
    "emergency_contact",
    "emergency_contacts",
    "contact_visibility",
    "membership_status",
    "date_joined",
    "private_glider_checkride_date",
    "instructor",
    "towpilot",
    "duty_officer",
    "assistant_duty_officer",
    "director",
    "member_manager",
    "rostermeister",
    "webmaster",
    "secretary",
    "treasurer",
    "stats_monger",
    "safety_officer",
    "address",
    "city",
    "state_code",
    "state_freeform",
    "zip_code",
    "country",
    "pilot_certificate_number",
    "SSA_member_number",
    "legacy_username",
    "ssa_url",
    "glider_rating",
    "public_notes",
    "private_notes",
)

# These fields change a member's roles or Django account privileges. They
# remain in the complete CSV schema for superuser imports and exports, but
# must not be accepted from the limited member-editor import path.
MEMBER_CSV_PRIVILEGE_FIELDS = frozenset(
    {
        "is_superuser",
        "is_staff",
        "groups",
        "user_permissions",
        "membership_status",
        "instructor",
        "towpilot",
        "duty_officer",
        "assistant_duty_officer",
        "director",
        "member_manager",
        "rostermeister",
        "webmaster",
        "secretary",
        "treasurer",
        "stats_monger",
        "safety_officer",
    }
)
SAFE_MEMBER_CSV_FIELDS = tuple(
    field for field in MEMBER_CSV_FIELDS if field not in MEMBER_CSV_PRIVILEGE_FIELDS
)

EMERGENCY_CONTACT_CSV_FIELDS = (
    "name",
    "relationship",
    "home_phone",
    "mobile_phone",
    "preferred_contact_method",
    "preferred_contact_details",
    "address",
)


def serialize_emergency_contacts(member):
    """Serialize structured contacts as a JSON array for the member CSV."""
    contacts = member.emergency_contacts.all()
    return json.dumps(
        [
            {field: getattr(contact, field) for field in EMERGENCY_CONTACT_CSV_FIELDS}
            for contact in contacts
        ],
        ensure_ascii=False,
    )


def parse_emergency_contacts(raw_value):
    """Validate and normalize the structured contacts JSON column."""
    if raw_value in (None, ""):
        return []

    try:
        contacts = json.loads(raw_value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Emergency contacts must be a JSON array.") from exc

    if not isinstance(contacts, list):
        raise ValueError("Emergency contacts must be a JSON array.")

    parsed_contacts = []
    for index, contact in enumerate(contacts, start=1):
        if not isinstance(contact, dict):
            raise ValueError(f"Emergency contact {index} must be a JSON object.")

        unknown_fields = set(contact) - set(EMERGENCY_CONTACT_CSV_FIELDS)
        if unknown_fields:
            raise ValueError(
                f"Emergency contact {index} contains unsupported fields: "
                f"{', '.join(sorted(unknown_fields))}."
            )

        name = contact.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Emergency contact {index} must include a name.")

        parsed_contact = {}
        for field in EMERGENCY_CONTACT_CSV_FIELDS:
            value = contact.get(field, "")
            if not isinstance(value, str):
                raise ValueError(
                    f"Emergency contact {index} field '{field}' must be text."
                )
            parsed_contact[field] = value
        parsed_contacts.append(parsed_contact)

    return parsed_contacts


def _validate_contact_visibility(visibility):
    """Validate per-field contact sharing preferences."""
    if not isinstance(visibility, dict):
        raise ValueError("Contact visibility must be a JSON object.")

    supported_fields = {"email", "phone", "address"}
    unknown_fields = set(visibility) - supported_fields
    if unknown_fields:
        raise ValueError(
            "Contact visibility contains unsupported fields: "
            f"{', '.join(sorted(unknown_fields))}."
        )

    supported_preferences = {"inherit", "share", "hide"}
    for field, preference in visibility.items():
        if not isinstance(preference, str) or preference not in supported_preferences:
            raise ValueError(
                f"Contact visibility for '{field}' must be inherit, share, or hide."
            )
    return visibility


def serialize_contact_visibility(member):
    """Serialize validated per-field contact preferences as JSON."""
    return json.dumps(
        _validate_contact_visibility(member.contact_visibility),
        ensure_ascii=False,
    )


def parse_contact_visibility(raw_value):
    """Validate and normalize the contact visibility JSON column."""
    if raw_value in (None, ""):
        return {}

    try:
        visibility = json.loads(raw_value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Contact visibility must be a JSON object.") from exc

    return _validate_contact_visibility(visibility)


class MemberResource(resources.ModelResource):
    """Normalize imported member fields before persistence."""

    emergency_contacts = fields.Field(
        column_name="emergency_contacts",
        readonly=True,
    )
    contact_visibility = fields.Field(
        column_name="contact_visibility",
        readonly=True,
    )

    _SSA_NULL_TOKENS = {"", "0", "null", "none", "na", "n/a", "unknown"}
    _LEGACY_USERNAME_NULL_TOKENS = {"", "0", "null", "none", "na", "n/a", "unknown"}

    class Meta:
        model = Member
        fields = MEMBER_CSV_FIELDS

    def filter_export(self, queryset, **kwargs):
        queryset = super().filter_export(queryset, **kwargs)
        return queryset.prefetch_related("emergency_contacts")

    def dehydrate_emergency_contacts(self, member):
        return serialize_emergency_contacts(member)

    def dehydrate_contact_visibility(self, member):
        return serialize_contact_visibility(member)

    def before_import(self, dataset, **kwargs):
        """Preload usernames once to avoid per-row existence queries during import."""
        self._batch_usernames = defaultdict(set)
        self._token_reservations: dict = (
            {}
        )  # row_token -> currently reserved username_key
        self._existing_usernames = defaultdict(set)
        self._pk_current_username_key: dict = {}
        self._pk_current_username: dict = {}
        for pk, username in (
            Member.objects.exclude(username__isnull=True)
            .exclude(username="")
            .values_list("pk", "username")
        ):
            username_key = self._username_key(username)
            self._existing_usernames[username_key].add(pk)
            self._pk_current_username_key[pk] = username_key
            self._pk_current_username[pk] = username

    @staticmethod
    def _username_key(username):
        return username.casefold()

    def _normalize_username(self, raw_value):
        if raw_value is None:
            return ""

        username = str(raw_value).strip().lower()
        max_length = Member._meta.get_field("username").max_length
        username = username[:max_length]
        if not username:
            return ""

        # Keep imported usernames in the same lower-case ASCII family used by
        # generated usernames and reject malformed values.
        if not re.fullmatch(r"[a-z0-9._@+-]+", username):
            return ""

        try:
            Member._meta.get_field("username").run_validators(username)
        except ValidationError:
            return ""

        return username

    @staticmethod
    def _make_base_username(first_name: str, last_name: str) -> str:
        """Build the canonical first.last base username without any DB lookups."""
        first_clean = re.sub(r"[^A-Za-z]", "", first_name).lower()
        last_clean = re.sub(r"[^A-Za-z]", "", last_name).lower()

        if not first_clean and not last_clean:
            base = "user"
        elif not first_clean:
            base = last_clean
        elif not last_clean:
            base = first_clean
        else:
            base = f"{first_clean}.{last_clean}"

        max_length = Member._meta.get_field("username").max_length
        return base[:max_length]

    def _reserve_in_batch(self, row_token, username, current_pk=None):
        """Reserve a username for a row token, releasing any prior reservation."""
        new_key = self._username_key(username)
        prev_key = self._token_reservations.get(row_token)
        if prev_key is not None and prev_key != new_key:
            self._batch_usernames[prev_key].discard(row_token)
        self._batch_usernames[new_key].add(row_token)
        self._token_reservations[row_token] = new_key

        # Keep the preloaded existing-username index aligned with in-batch
        # renames for existing members so freed names can be reclaimed later
        # in the same import run.
        if current_pk is not None:
            prev_existing_key = self._pk_current_username_key.get(current_pk)
            if prev_existing_key is not None and prev_existing_key != new_key:
                self._existing_usernames[prev_existing_key].discard(current_pk)
            self._existing_usernames[new_key].add(current_pk)
            self._pk_current_username_key[current_pk] = new_key
            self._pk_current_username[current_pk] = username

    def _preserve_existing_username_if_missing(self, instance):
        """Keep username stable for updates when incoming value normalizes to empty."""
        if instance.pk is None:
            return False

        candidate = self._normalize_username(instance.username)
        if candidate:
            return False

        preserved_username = self._pk_current_username.get(instance.pk)
        if not preserved_username:
            return False

        self._reserve_in_batch(instance.pk, preserved_username, current_pk=instance.pk)
        instance.username = preserved_username
        return True

    def _username_is_taken(self, username, current_pk=None, row_token=None):
        username_key = self._username_key(username)
        existing_with_key = self._existing_usernames.get(username_key, set())

        if current_pk is not None:
            existing_with_key = existing_with_key - {current_pk}

        batch_reserved_by = self._batch_usernames.get(username_key, set())
        if row_token is not None:
            batch_reserved_by = batch_reserved_by - {row_token}

        return bool(existing_with_key) or bool(batch_reserved_by)

    @staticmethod
    def _append_suffix(base_username, counter):
        max_length = Member._meta.get_field("username").max_length
        suffix = str(counter)
        if max_length is None:
            return f"{base_username}{suffix}"
        truncated_base = base_username[: max_length - len(suffix)]
        return f"{truncated_base}{suffix}"

    def _reserve_unique_username(self, instance, requested_username):
        candidate = self._normalize_username(requested_username)
        current_pk = instance.pk
        # Use pk for existing instances, id(instance) for new ones — each new
        # instance object has a unique id() so same-file new-row collisions
        # are correctly detected rather than blindly excluded.
        row_token = current_pk if current_pk is not None else id(instance)

        if candidate and not self._username_is_taken(
            candidate, current_pk=current_pk, row_token=row_token
        ):
            self._reserve_in_batch(row_token, candidate, current_pk=current_pk)
            return candidate

        # Build the canonical first.last base without DB queries; uniqueness
        # is enforced entirely by the in-memory preloaded set + batch tracking.
        base_candidate = self._make_base_username(
            instance.first_name or "",
            instance.last_name or "",
        )

        if not self._username_is_taken(
            base_candidate, current_pk=current_pk, row_token=row_token
        ):
            self._reserve_in_batch(row_token, base_candidate, current_pk=current_pk)
            return base_candidate

        counter = 1
        username = self._append_suffix(base_candidate, counter)
        while self._username_is_taken(
            username, current_pk=current_pk, row_token=row_token
        ):
            counter += 1
            username = self._append_suffix(base_candidate, counter)

        self._reserve_in_batch(row_token, username, current_pk=current_pk)
        return username

    @staticmethod
    def _normalize_nullable_value(raw_value, null_tokens):
        if raw_value is None:
            return None

        normalized = str(raw_value).strip()
        if normalized.lower() in null_tokens:
            return None
        return normalized

    def before_import_row(self, row, **kwargs):
        """Treat placeholder SSA values as missing so unique constraint is not hit."""
        if "emergency_contacts" in row:
            contacts = parse_emergency_contacts(row["emergency_contacts"])
            for contact in contacts:
                EmergencyContact(**contact).full_clean(exclude=["member"])
        if "contact_visibility" in row:
            parse_contact_visibility(row["contact_visibility"])

        # Omitted columns leave stored values intact. An explicitly blank
        # column still requests normalization and identity validation.
        if "SSA_member_number" in row:
            row["SSA_member_number"] = self._normalize_nullable_value(
                row["SSA_member_number"], self._SSA_NULL_TOKENS
            )
        if "legacy_username" in row:
            row["legacy_username"] = self._normalize_nullable_value(
                row["legacy_username"], self._LEGACY_USERNAME_NULL_TOKENS
            )
        # The empty sentinel tells before_save_instance to restore the exact
        # stored username instead of normalizing it as a requested rename.
        row["username"] = self._normalize_username(row.get("username"))

    def after_import_row(self, row, row_result, **kwargs):
        """Replace related contacts when the CSV includes the JSON column."""
        super().after_import_row(row, row_result, **kwargs)
        if (
            row_result.object_id is None
            or row_result.import_type == RowResult.IMPORT_TYPE_DELETE
        ):
            return

        has_emergency_contacts = "emergency_contacts" in row
        has_contact_visibility = "contact_visibility" in row
        if not has_emergency_contacts and not has_contact_visibility:
            return

        member = Member.objects.get(pk=row_result.object_id)
        if has_emergency_contacts:
            contacts = parse_emergency_contacts(row["emergency_contacts"])
            replacement_contacts = [
                EmergencyContact(member=member, **contact) for contact in contacts
            ]
            for contact in replacement_contacts:
                contact.full_clean()
            member.emergency_contacts.all().delete()
            EmergencyContact.objects.bulk_create(replacement_contacts)
        if has_contact_visibility:
            member.contact_visibility = parse_contact_visibility(
                row["contact_visibility"]
            )
            member.save(update_fields=["contact_visibility"])

    def import_instance(self, instance, row, **kwargs):
        from .email_identity import normalize_email

        super().import_instance(instance, row, **kwargs)
        if "email" in row:
            instance.email = normalize_email(instance.email)

    def validate_instance(
        self, instance, import_validation_errors=None, validate_unique=True
    ):
        from .email_identity import validate_email_available

        errors = dict(import_validation_errors or {})
        try:
            validate_email_available(
                Member.objects.all(), instance.email, exclude_pk=instance.pk
            )
        except ValidationError as exc:
            errors.update(exc.message_dict)
        return super().validate_instance(instance, errors, validate_unique)

    def before_save_instance(self, instance, row, **kwargs):
        """Enforce NULL (not empty string) for missing values on final save path."""
        if not self._preserve_existing_username_if_missing(instance):
            instance.username = self._reserve_unique_username(
                instance, instance.username
            )

        # Imported users bypass create_user(); ensure new accounts cannot auth
        # until credentials are explicitly configured.
        if instance._state.adding and not instance.password:
            instance.set_unusable_password()

        if "SSA_member_number" in row:
            instance.SSA_member_number = self._normalize_nullable_value(
                instance.SSA_member_number, self._SSA_NULL_TOKENS
            )
        if "legacy_username" in row:
            instance.legacy_username = self._normalize_nullable_value(
                instance.legacy_username, self._LEGACY_USERNAME_NULL_TOKENS
            )


class SafeMemberImportResource(MemberResource):
    """Member import resource with account-privilege fields removed.

    This resource is selected only for non-superusers in the admin. Keeping
    the complete :class:`MemberResource` available preserves the existing
    superuser import/export format while making a crafted CSV header unable
    to reach role fields through the limited editor workflow.
    """

    # Subclassing the parent Meta keeps import_export's metaclass option
    # loading (which reads inherited attributes via dir()) working the same
    # as a standalone declaration, and satisfies pyright's rule that a
    # redeclared nested class must be a subtype of the one it overrides.
    class Meta(MemberResource.Meta):
        model = Member
        fields = SAFE_MEMBER_CSV_FIELDS

    def before_save_instance(self, instance, row, **kwargs):
        from .services.member_administration import (
            IDENTITY_FIELDS,
            protected_identity,
            validate_new_member,
        )

        super().before_save_instance(instance, row, **kwargs)
        if instance._state.adding:
            validate_new_member(instance)
        else:
            original = Member.objects.get(pk=instance.pk)
            if protected_identity(original) and any(
                getattr(instance, field) != getattr(original, field)
                for field in IDENTITY_FIELDS
            ):
                raise ValidationError(
                    "Cannot import identity changes for protected accounts."
                )
