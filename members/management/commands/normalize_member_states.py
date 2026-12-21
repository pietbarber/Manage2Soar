"""
Repair member state data created before spelled-out US state names were
recognized on approval (issue #1227).

Members with an empty ``state_code`` and a freeform value that
``normalize_us_state`` resolves ("Maryland", " maryland ", "MD") can be moved
into the structured state dropdown automatically. Anything else is reported,
never written:

- Safe write set: ``country="US"``, empty ``state_code``, non-empty
  ``state_freeform`` that resolves to a US state code -> set ``state_code``
  and clear ``state_freeform``. A populated ``state_code`` is never
  overwritten.
- Report (a): empty ``state_code`` rows whose freeform does NOT resolve
  (misspellings, non-US regions, PR/VI/etc.) — for human judgment.
- Report (b): rows with a populated ``state_code`` AND a non-empty freeform —
  the empty-code query can't see them; reports where the freeform resolves to
  a different code (possible conflict) and where it doesn't resolve at all.
  Nothing is written for any reported row.

Defaults to a dry run; pass --apply to perform the safe writes. Prints the
full plan (fixes + both report sections) either way.
"""

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from members.constants.locations import normalize_us_state
from members.models import Member


class Command(BaseCommand):
    help = (
        "Set state_code for US members whose state is a recognizable "
        "freeform value, and report rows that need human judgment."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Perform the safe writes (default is a dry run).",
        )

    def handle(self, *args, **options):
        apply = options["apply"]

        has_freeform = ~Q(state_freeform__isnull=True) & ~Q(state_freeform="")
        empty_code = (
            Member.objects.filter(Q(state_code__isnull=True) | Q(state_code=""))
            .filter(has_freeform)
            .order_by("pk")
        )
        populated_code = (
            Member.objects.filter(state_code__gt="").filter(has_freeform).order_by("pk")
        )

        fixes = []  # (member, code) — the safe write set
        unresolvable = []  # report (a): empty code, freeform not recognized
        conflicts = []  # report (b1): populated code, freeform resolves elsewhere
        populated_unresolvable = []  # report (b2): populated code, not recognized

        for member in empty_code:
            code = normalize_us_state(member.state_freeform)
            if not code:
                unresolvable.append(member)
            elif member.country == "US":
                fixes.append((member, code))
            else:
                # Resolves to a US code but the member record is not flagged
                # US (legacy/foreign record): leave it alone, report nothing
                # extra — the freeform is still valid data for non-US records.
                pass

        for member in populated_code:
            code = normalize_us_state(member.state_freeform)
            if not code:
                populated_unresolvable.append(member)
            elif code != (member.state_code or "").strip().upper():
                conflicts.append((member, code))

        mode = "APPLYING" if apply else "DRY RUN"
        self.stdout.write(f"=== normalize_member_states ({mode}) ===\n")

        self.stdout.write(
            f"Safe fixes ({len(fixes)}): US members, empty state_code, "
            "resolvable freeform"
        )
        for member, code in fixes:
            self.stdout.write(
                f"  Member {member.pk}: state_freeform "
                f"{member.state_freeform!r} -> state_code {code}"
            )
        if not fixes:
            self.stdout.write("  (none)")

        self.stdout.write(
            f"\nReport (a) — empty state_code, unrecognized freeform "
            f"({len(unresolvable)}); NOT modified:"
        )
        for member in unresolvable:
            self.stdout.write(
                f"  Member {member.pk}: country={member.country!r}, "
                f"state_freeform={member.state_freeform!r}"
            )
        if not unresolvable:
            self.stdout.write("  (none)")

        self.stdout.write(
            f"\nReport (b) — populated state_code with freeform "
            f"({len(conflicts) + len(populated_unresolvable)}); NOT modified:"
        )
        self.stdout.write("  Conflicting (freeform resolves to a different code):")
        for member, code in conflicts:
            self.stdout.write(
                f"  Member {member.pk}: state_code={member.state_code!r}, "
                f"state_freeform={member.state_freeform!r} "
                f"(resolves to {code})"
            )
        if not conflicts:
            self.stdout.write("    (none)")
        self.stdout.write("  Unrecognized freeform:")
        for member in populated_unresolvable:
            self.stdout.write(
                f"  Member {member.pk}: state_code={member.state_code!r}, "
                f"state_freeform={member.state_freeform!r}"
            )
        if not populated_unresolvable:
            self.stdout.write("    (none)")

        if not apply:
            self.stdout.write(
                f"\nDry run only — re-run with --apply to write the "
                f"{len(fixes)} safe fix(es)."
            )
            return

        skipped = 0
        with transaction.atomic():
            for member, code in fixes:
                # Fail closed (same pattern as reconcile_application_member):
                # re-check the planned safety conditions at write time so an
                # edit that landed after the plan was built is never
                # overwritten.
                updated = (
                    Member.objects.filter(pk=member.pk)
                    .filter(Q(state_code__isnull=True) | Q(state_code=""))
                    .filter(state_freeform=member.state_freeform)
                    .update(state_code=code, state_freeform="")
                )
                if updated == 0:
                    skipped += 1
        self.stdout.write(
            self.style.SUCCESS(f"Applied {len(fixes) - skipped} state fix(es).")
        )
        if skipped:
            self.stdout.write(
                self.style.WARNING(
                    f"Skipped {skipped} row(s) whose state changed after the "
                    "plan was built; they were not modified."
                )
            )
