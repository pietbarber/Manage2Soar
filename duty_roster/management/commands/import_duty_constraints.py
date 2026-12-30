"""Management command that imports duty constraints from a legacy JSON file.

Reads a list of member records from the given file. For each record whose
``name`` fuzzy-matches a member's ``full_display_name`` (``difflib``, cutoff
0.85) it creates the ``DutyPreference`` if the member has none and adds
``DutyPairing``, ``DutyAvoidance`` and ``MemberBlackout`` rows with
``get_or_create``; other records are skipped with a warning.

A preference the import creates takes ``preferred_day``, ``comment``,
``dont_schedule`` and ``last_duty_date`` from the record. The comment is the
record's ``comment``, or its ``web-comment`` when ``comment`` is missing, null,
empty or otherwise falsy. The file has no assignment rate, so the new row's
``max_assignments_per_month`` is the tenant default the member was already
scheduled under, limited to the field's range
(``roster_generator.default_rate_for_new_preference``). That is then a saved
per-member rate and no longer follows changes to the tenant default.

A preference that already exists is treated as the member's own:
``dont_schedule`` and ``max_assignments_per_month`` are never changed, in
either direction, so an opt-out or a rate of 0 survives. Of
``preferred_day``, ``comment`` and ``last_duty_date`` only a field that is
empty is filled from the record; a value already there is kept, and one the
member cleared is filled again. A ``dont-schedule`` value that differs from
the existing row's flag gets a warning naming the member and both values.

``dont-schedule`` is recognised as true (``true``, ``1``, ``yes``, ``y``) or
false (``false``, ``0``, ``no``, ``n``) without regard to case or surrounding
spaces; null, empty, only spaces or missing says nothing. Any other value
skips the whole record with a warning and imports nothing for it, nor for any
later record in the file that resolves to the same member. A member who has
no preference when the record is reached still has none, and a corrected file
creates it with the opt-out it meant. A member who already has one, including
one created by an earlier record in the same run, keeps it unchanged, and the
corrected file's opt-out then only gets the "differs" warning.

Running the same file again leaves every preference as it is, apart from
refilling a field cleared since. The related rows are different: the command
cannot tell a pairing, avoidance or blackout the member deleted from one that
was never imported, so a rerun creates those again. It never duplicates or
removes one.

``preferred-day`` is read without regard to case or surrounding spaces and
accepts ``sat``, ``sun``, ``saturday`` and ``sunday``, stored as ``sat`` or
``sun``; null, empty or only spaces says nothing. ``last-duty-date`` is read
as ``YYYY-MM-DD`` or ``MM/DD/YYYY`` and a blackout date as ``MM/DD/YYYY``.
Any other preferred day, and a date that does not parse, is warned about and
left out; the rest of the record is imported.

Two records can resolve to the same member (the same name twice, or a fuzzy
match landing on a member who has a record of their own). The first that is
not skipped creates the preference if the member has none, and a later one
meets an existing row:
it can fill fields the first left empty but cannot change the opt-out or
anything set. Both records' pairings, avoidances and blackouts are added.
Once one of them is skipped for its ``dont-schedule`` value, every later
record for that member is skipped too.

Built on plain ``BaseCommand``, so it has no job lock and no ``--dry-run``.
There is no transaction around the import either: a failure part-way leaves
the earlier records imported, and for the record it stopped in, the
preference and whichever related rows were already added. A preference is
created in a single INSERT with all the record's values, so it is never left
half-filled.
"""

import difflib
import json
from datetime import datetime

from django.core.management.base import BaseCommand

from duty_roster.models import (
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    MemberBlackout,
)
from duty_roster.roster_generator import default_rate_for_new_preference
from members.models import Member

# dont-schedule spellings, compared after str(), strip() and lower(), so the
# JSON booleans and the numbers 0 and 1 are covered too.
TRUE_VALUES = ("true", "1", "yes", "y")
FALSE_VALUES = ("false", "0", "no", "n")


def parse_dont_schedule(value):
    """Return what a record's ``dont-schedule`` value says.

    ``True`` or ``False`` for a recognised value and ``None`` when the record
    says nothing (missing, null, empty or only spaces). Raises ``ValueError``
    for anything else: reading an unknown value as "false" would create the
    member's preference without an opt-out the file may have meant, and later
    runs never change an existing preference's opt-out.
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    raise ValueError(value)


# Fields the import may fill on a preference that already exists, and then
# only where the row holds nothing. dont_schedule is deliberately not here.
FILL_IF_EMPTY_FIELDS = ("preferred_day", "comment", "last_duty_date")
# Full day names accepted for preferred-day, mapped to the stored choice.
DAY_NAME_TO_CHOICE = {"saturday": "sat", "sunday": "sun"}
LAST_DUTY_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y")


class Command(BaseCommand):
    help = (
        "Import duty constraints and preferences from a legacy membership.json "
        "file. A preference that already exists keeps its opt-out, assignment "
        "rate and every other value it holds; only its empty fields are filled. "
        "A record with an unrecognised dont-schedule value is skipped whole. "
        "Pairings, avoidances and blackouts are added if missing, including "
        "ones deleted since an earlier import."
    )

    def add_arguments(self, parser):
        parser.add_argument("json_file", type=str)

    def _preference_values(self, raw, name):
        """Return the ``DutyPreference`` field values a record states.

        ``dont-schedule`` is not read here: ``handle`` parses it first, because
        an unrecognised value skips the whole record.

        A field the record leaves out, or gives as null or empty, is not in
        the result. A value the field cannot hold is warned about and left
        out as well, so it can never fail at the database: a
        ``preferred-day`` that is not recognised, and a ``last-duty-date``
        that does not parse (a non-string one is read as its text first).

        ``preferred-day`` is read without regard to case or surrounding
        spaces, and is stored as the field's choice value: ``sat`` or ``sun``,
        with ``saturday`` and ``sunday`` accepted for them.
        """
        values = {}

        preferred_day = raw.get("preferred-day")
        if preferred_day not in (None, ""):
            day_field = DutyPreference._meta.get_field("preferred_day")
            valid_days = [value for value, _label in day_field.choices or ()]
            normalised_day = str(preferred_day).strip().lower()
            normalised_day = DAY_NAME_TO_CHOICE.get(normalised_day, normalised_day)
            if normalised_day in valid_days:
                values["preferred_day"] = normalised_day
            elif normalised_day:
                self.stdout.write(
                    self.style.WARNING(
                        f"Bad preferred-day for {name}: {preferred_day} "
                        f"(expected one of {', '.join(valid_days)}, "
                        f"{', '.join(DAY_NAME_TO_CHOICE)})"
                    )
                )

        # A null, empty or otherwise falsy value (false, 0, []) in either key
        # says nothing. A spaces-only string is kept as it is.
        comment = raw.get("comment") or raw.get("web-comment")
        if comment:
            values["comment"] = str(comment)

        last_duty_date = raw.get("last-duty-date")
        if last_duty_date not in (None, ""):
            for fmt in LAST_DUTY_DATE_FORMATS:
                try:
                    values["last_duty_date"] = datetime.strptime(
                        str(last_duty_date), fmt
                    ).date()
                    break
                except ValueError:
                    continue
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f"Bad last-duty-date for {name}: {last_duty_date}"
                    )
                )

        return values

    def handle(self, *args, **options):
        with open(options["json_file"], "r", encoding="utf-8") as f:
            data = json.load(f)

        members = list(Member.objects.all())
        name_map = {m.full_display_name: m for m in members}
        name_list = list(name_map.keys())

        def resolve(name):
            matches = difflib.get_close_matches(name, name_list, n=1, cutoff=0.85)
            return name_map[matches[0]] if matches else None

        # Members whose record was skipped for an unrecognised dont-schedule.
        skipped_member_ids = set()

        for raw in data:
            name = raw.get("name")
            member = resolve(name)
            if not member:
                self.stdout.write(self.style.WARNING(f"Skipping {name} (no handle)"))
                continue
            if member.pk in skipped_member_ids:
                # A later record for the same member would otherwise create
                # the preference without the opt-out the skipped one may hold.
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping {name}: an earlier record for "
                        f"{member.full_display_name} was skipped. "
                        "Nothing imported for this record."
                    )
                )
                continue

            # DutyPreference. Every value is worked out before the row is
            # touched, and a new row is written in one INSERT with all of them:
            # the command runs without a transaction, and a row created bare
            # and filled in afterwards could be left without its opt-out, which
            # a rerun would then treat as the member's own choice.
            try:
                dont_schedule = parse_dont_schedule(raw.get("dont-schedule"))
            except ValueError:
                # Nothing is imported for this record or any later one for
                # the member. If the member has no preference at this point,
                # they still have none, and a corrected file creates it with
                # the opt-out the file meant.
                skipped_member_ids.add(member.pk)
                self.stdout.write(
                    self.style.WARNING(
                        f"Skipping {name}: unrecognised dont-schedule value "
                        f"{raw.get('dont-schedule')!r} (expected one of "
                        f"{', '.join(TRUE_VALUES + FALSE_VALUES)}). "
                        "Nothing imported for this record."
                    )
                )
                continue
            values = self._preference_values(raw, name)
            if dont_schedule is not None:
                values["dont_schedule"] = dont_schedule
            pref, created = DutyPreference.objects.get_or_create(
                member=member,
                defaults={
                    "max_assignments_per_month": default_rate_for_new_preference(),
                    **values,
                },
            )
            if not created:
                # An existing row is the member's own: its opt-out and rate
                # stay as they are, and only empty fields are filled.
                filled = [
                    field_name
                    for field_name in FILL_IF_EMPTY_FIELDS
                    if field_name in values and getattr(pref, field_name) in (None, "")
                ]
                for field_name in filled:
                    setattr(pref, field_name, values[field_name])
                if filled:
                    pref.save(update_fields=filled)
                if dont_schedule is not None and dont_schedule != pref.dont_schedule:
                    self.stdout.write(
                        self.style.WARNING(
                            f"{name} already has a preference with "
                            f"dont_schedule={pref.dont_schedule}; the file says "
                            f"{dont_schedule}. Not changed."
                        )
                    )

            # DutyPairing
            pair_with = raw.get("schedule-with-member")
            if pair_with:
                other = resolve(pair_with)
                if other:
                    DutyPairing.objects.get_or_create(member=member, pair_with=other)

            # DutyAvoidance
            avoid = raw.get("dont-schedule-with-member")
            if avoid:
                avoid_member = resolve(avoid)
                if avoid_member:
                    DutyAvoidance.objects.get_or_create(
                        member=member, avoid_with=avoid_member
                    )

            # MemberBlackout
            for bdate in raw.get("blackouts", []):
                try:
                    blackout_date = datetime.strptime(str(bdate), "%m/%d/%Y").date()
                    MemberBlackout.objects.get_or_create(
                        member=member, date=blackout_date
                    )
                except ValueError:
                    self.stdout.write(
                        self.style.WARNING(f"Invalid blackout date for {name}: {bdate}")
                    )

            self.stdout.write(self.style.SUCCESS(f"✅ Imported constraints for {name}"))
