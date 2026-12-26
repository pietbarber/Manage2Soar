"""Management command that scores roster generation on a synthetic season.

Calls ``generate_duty_dataset`` with ``flush`` to build synthetic members
under ``--username-prefix``, then runs ``generate_roster`` over 1 March to 15
December of ``--year`` in chunks of ``--chunk-months``. Each chunk is saved as
``DutyAssignment`` rows before the next one is generated, so later chunks see
the earlier workload. The metrics are written to stdout as text or, with
``--json``, as JSON. Built on plain ``BaseCommand``.

Things to know before editing or running it:

- The work runs in one transaction that is rolled back at the end unless
  ``--keep-data`` is given. Inside it the command sets
  ``SiteConfiguration.use_ortools_scheduler`` from ``--scheduler``, blanks the
  operational season periods, and creates a ``SiteConfiguration`` if there is
  none.
- It raises ``CommandError`` when an active member exists outside the
  synthetic username prefix.
- Avatar files written for synthetic members are outside the transaction; the
  command deletes the ones created by the run when the data is not kept. A
  file written with ``--output`` is not removed by the rollback.
"""

import calendar
import json
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from duty_roster.models import (
    DutyAssignment,
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    MemberBlackout,
)
from duty_roster.roster_generator import clear_operational_season_cache, generate_roster
from members.constants.membership import DEFAULT_ROLES
from members.models import Member
from siteconfig.models import SiteConfiguration

from .generate_duty_dataset import (
    DATASET_SIZES,
    DEFAULT_SEED,
    DEFAULT_START_DATE,
    MEMBER_ROLE_FIELDS,
    PERCENT_FIELDS_BY_ROLE,
)

SEASON_START_MONTH = 3
SEASON_END_MONTH = 12
SEASON_END_DAY = 15


def season_window(year):
    """Return the inclusive synthetic season window for ``year``."""
    return date(year, SEASON_START_MONTH, 1), date(
        year, SEASON_END_MONTH, SEASON_END_DAY
    )


def build_chunks(start_date, end_date, chunk_months):
    """Split an inclusive date window into calendar-month-aligned chunks."""
    if chunk_months < 1:
        raise CommandError("--chunk-months must be at least 1")
    if start_date > end_date:
        raise CommandError("--start-date must not be after --end-date")

    chunks = []
    cursor = start_date
    while cursor <= end_date:
        last_month_index = cursor.year * 12 + cursor.month - 1 + chunk_months - 1
        chunk_year, zero_based_month = divmod(last_month_index, 12)
        chunk_month = zero_based_month + 1
        last_day = calendar.monthrange(chunk_year, chunk_month)[1]
        chunk_end = min(date(chunk_year, chunk_month, last_day), end_date)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def _variance(values):
    counts = list(values)
    if not counts:
        return 0.0
    mean = sum(counts) / len(counts)
    return sum((count - mean) ** 2 for count in counts) / len(counts)


def _effective_preference_percent(member, role, pref):
    """Mirror the scheduler's effective preference weight for a role (0-100)."""
    if pref is None or member is None:
        return 100.0
    field = PERCENT_FIELDS_BY_ROLE.get(role)
    if not field:
        return 100.0
    percent = float(getattr(pref, field, 0) or 0)
    eligible = [
        eligible_role
        for eligible_role, role_field in MEMBER_ROLE_FIELDS.items()
        if getattr(member, role_field)
    ]
    if len(eligible) <= 1:
        return 100.0 if percent == 0 else percent
    eligible_percents = [
        float(getattr(pref, PERCENT_FIELDS_BY_ROLE.get(r, ""), 0) or 0)
        for r in eligible
        if r in PERCENT_FIELDS_BY_ROLE
    ]
    if eligible_percents and all(value == 0 for value in eligible_percents):
        return 100.0
    return percent


def _quality_metrics(schedule, roles, preferences, members):
    """Preference, weekend-double, and rest-spacing quality metrics."""
    preferences = preferences or {}
    members = members or {}
    rows = []
    dates_by_member = defaultdict(list)
    for entry in schedule:
        day = entry["date"]
        for role in roles:
            member_id = entry.get("slots", {}).get(role)
            if member_id is None:
                continue
            rows.append((member_id, role, day))
            dates_by_member[member_id].append(day)

    preference_scores = []
    top_role_hits = 0
    top_role_total = 0
    preferred_day_hits = 0
    preferred_day_total = 0
    for member_id, role, day in rows:
        member = members.get(member_id)
        pref = preferences.get(member_id)
        score = _effective_preference_percent(member, role, pref)
        preference_scores.append(score)
        if member is not None:
            eligible = [
                r
                for r, field in MEMBER_ROLE_FIELDS.items()
                if getattr(member, field) and r in PERCENT_FIELDS_BY_ROLE
            ]
            if eligible:
                top = max(
                    _effective_preference_percent(member, r, pref) for r in eligible
                )
                top_role_total += 1
                if score >= top:
                    top_role_hits += 1
        if pref is not None and pref.preferred_day in ("sat", "sun"):
            wanted = 5 if pref.preferred_day == "sat" else 6
            preferred_day_total += 1
            if day.weekday() == wanted:
                preferred_day_hits += 1

    same_weekend_doubles = 0
    weekend_double_violations = 0
    adjacent_weekend_repeats = 0
    rest_gaps = []
    for member_id, days in dates_by_member.items():
        day_set = set(days)
        pref = preferences.get(member_id)
        allows_double = bool(pref and pref.allow_weekend_double)
        for day in day_set:
            if day.weekday() == 5 and (day + timedelta(days=1)) in day_set:
                same_weekend_doubles += 1
                if not allows_double:
                    weekend_double_violations += 1
        weekends = {
            day - timedelta(days=day.weekday() - 5)
            for day in day_set
            if day.weekday() in (5, 6)
        }
        adjacent_weekend_repeats += sum(
            weekend + timedelta(days=7) in weekends for weekend in weekends
        )
        ordered = sorted(day_set)
        rest_gaps.extend(
            (right - left).days for left, right in zip(ordered, ordered[1:])
        )

    return {
        "preference_score": (
            round(sum(preference_scores) / len(preference_scores), 2)
            if preference_scores
            else 0.0
        ),
        "preference_assignments": len(preference_scores),
        "top_role_match_rate": (
            round(100.0 * top_role_hits / top_role_total, 2) if top_role_total else 0.0
        ),
        "top_role_assignments": top_role_total,
        "preferred_day_match_rate": (
            round(100.0 * preferred_day_hits / preferred_day_total, 2)
            if preferred_day_total
            else 0.0
        ),
        "preferred_day_assignments": preferred_day_total,
        "same_weekend_doubles": same_weekend_doubles,
        "weekend_double_violations": weekend_double_violations,
        "adjacent_weekend_repeats": adjacent_weekend_repeats,
        "rest_gaps_under_7d": sum(1 for gap in rest_gaps if gap < 7),
        "min_rest_gap_days": min(rest_gaps) if rest_gaps else None,
    }


def _season_preference_metrics(schedule, roles, preferences, members, pairings):
    """Measure requested role mixes and alignment with the less-used partner."""
    days_by_member = defaultdict(set)
    counts_by_member = defaultdict(Counter)
    for entry in schedule:
        for role, member_id in entry.get("slots", {}).items():
            if member_id is not None and role in roles:
                days_by_member[member_id].add(entry["date"])
                counts_by_member[member_id][role] += 1

    pairs = []
    for left, right in sorted(
        {tuple(sorted(pair)) for pair in pairings if pair[0] != pair[1]}
    ):
        left_days, right_days = days_by_member[left], days_by_member[right]
        possible = min(len(left_days), len(right_days))
        eligible = []
        for member_id in (left, right):
            member, pref = members.get(member_id), preferences.get(member_id)
            member_roles = {
                role
                for role in roles
                if member is not None
                and role in MEMBER_ROLE_FIELDS
                and getattr(member, MEMBER_ROLE_FIELDS[role])
                and _effective_preference_percent(member, role, pref) > 0
            }
            eligible.append(member_roles)
        can_share_day = any(a != b for a in eligible[0] for b in eligible[1])
        pairs.append(
            {
                "members": [left, right],
                "assignment_days": [len(left_days), len(right_days)],
                "aligned_days": len(left_days & right_days),
                "possible_aligned_days": possible,
                "distinct_roles_available": can_share_day,
            }
        )
    aligned = sum(pair["aligned_days"] for pair in pairs)
    possible = sum(pair["possible_aligned_days"] for pair in pairs)
    compatible_pairs = [pair for pair in pairs if pair["distinct_roles_available"]]
    compatible_aligned = sum(pair["aligned_days"] for pair in compatible_pairs)
    compatible_possible = sum(
        pair["possible_aligned_days"] for pair in compatible_pairs
    )

    mixes = []
    for member_id, counts in sorted(counts_by_member.items()):
        member, pref = members.get(member_id), preferences.get(member_id)
        if member is None or pref is None:
            continue
        targets = {
            role: getattr(pref, PERCENT_FIELDS_BY_ROLE[role], 0) or 0
            for role in roles
            if role in PERCENT_FIELDS_BY_ROLE
            and role in MEMBER_ROLE_FIELDS
            and getattr(member, MEMBER_ROLE_FIELDS[role])
        }
        targets = {role: value for role, value in targets.items() if value > 0}
        if len(targets) < 2:
            continue
        total = sum(counts.get(role, 0) for role in targets)
        if not total:
            continue
        denominator = sum(targets.values())
        deviation = (
            sum(
                abs(counts.get(role, 0) - total * target / denominator)
                for role, target in targets.items()
            )
            / 2
        )
        mixes.append(
            {
                "member_id": member_id,
                "assignments": total,
                "counts": {role: counts.get(role, 0) for role in targets},
                "target_percentages": targets,
                "deviation_assignments": round(deviation, 3),
            }
        )
    mix_total = sum(mix["assignments"] for mix in mixes)
    deviation = sum(mix["deviation_assignments"] for mix in mixes)
    return {
        "pairing": {
            "pairs": pairs,
            "aligned_days": aligned,
            "possible_aligned_days": possible,
            "alignment_rate": round(100 * aligned / possible, 2) if possible else None,
            "compatible_alignment_rate": (
                round(100 * compatible_aligned / compatible_possible, 2)
                if compatible_possible
                else None
            ),
        },
        "role_mix": {
            "members": mixes,
            "assignments": mix_total,
            "deviation_assignments": round(deviation, 3),
            "deviation_rate": (
                round(100 * deviation / mix_total, 2) if mix_total else None
            ),
        },
    }


def calculate_metrics(
    schedule, roles, blackouts, avoidances, preferences=None, members=None
):
    """Compute quality metrics for one generated schedule."""
    per_role = {
        role: {"total_days": len(schedule), "filled": 0, "fill_rate": 0.0}
        for role in roles
    }
    assignments = defaultdict(int)
    diagnostic_counts = Counter()
    blackout_violations = 0
    avoidance_violations = 0

    for entry in schedule:
        day = entry["date"]
        slots = entry.get("slots", {})
        assigned_today = []

        for role in roles:
            member_id = slots.get(role)
            if member_id is None:
                diagnostic = (entry.get("diagnostics") or {}).get(role)
                if isinstance(diagnostic, dict):
                    for reason, affected_members in diagnostic.get(
                        "reasons", {}
                    ).items():
                        if affected_members:
                            diagnostic_counts[reason] += 1
                continue

            per_role[role]["filled"] += 1
            assignments[member_id] += 1
            assigned_today.append(member_id)
            if (member_id, day) in blackouts:
                blackout_violations += 1

        for index, left in enumerate(assigned_today):
            for right in assigned_today[index + 1 :]:
                if (left, right) in avoidances or (right, left) in avoidances:
                    avoidance_violations += 1

    total_slots = len(schedule) * len(roles)
    filled_slots = sum(item["filled"] for item in per_role.values())
    for item in per_role.values():
        item["fill_rate"] = (
            round(100.0 * item["filled"] / item["total_days"], 2)
            if item["total_days"]
            else 0.0
        )

    quality = _quality_metrics(schedule, roles, preferences, members)
    return {
        "days": len(schedule),
        "total_slots": total_slots,
        "filled_slots": filled_slots,
        "unfilled_slots": total_slots - filled_slots,
        "fill_rate": (
            round(100.0 * filled_slots / total_slots, 2) if total_slots else 0.0
        ),
        "per_role": per_role,
        "fairness_variance": round(_variance(assignments.values()), 4),
        "blackout_violations": blackout_violations,
        "avoidance_violations": avoidance_violations,
        "empty_slot_diagnostic_counts": dict(sorted(diagnostic_counts.items())),
        "assignments_per_member": dict(sorted(assignments.items())),
        **quality,
    }


def serialize_schedule(schedule, roles):
    """Return a JSON-ready schedule with readable member identities."""
    assigned_ids = {
        member_id
        for entry in schedule
        for member_id in entry.get("slots", {}).values()
        if member_id is not None
    }
    members = {
        member.pk: {
            "id": member.pk,
            "username": member.username,
            "name": member.full_display_name,
        }
        for member in Member.objects.filter(pk__in=assigned_ids)
    }

    def describe(member_id):
        if member_id is None:
            return None
        return members.get(member_id, {"id": member_id})

    serialized = []
    for entry in schedule:
        slots = entry.get("slots", {})
        diagnostics = {}
        for role, diagnostic in (entry.get("diagnostics") or {}).items():
            if not isinstance(diagnostic, dict):
                continue
            diagnostics[role] = {
                "summary": diagnostic.get("summary"),
                "reasons": {
                    reason: names
                    for reason, names in diagnostic.get("reasons", {}).items()
                    if names
                },
            }
        serialized.append(
            {
                "date": entry["date"].isoformat(),
                "slots": {role: describe(slots.get(role)) for role in roles},
                "diagnostics": diagnostics,
            }
        )
    return serialized


def summarize(chunks, schedule=None, roles=None, preferences=None, members=None):
    """Aggregate per-chunk metrics into one season-level report."""
    totals = {
        "chunks": len(chunks),
        "days": 0,
        "total_slots": 0,
        "filled_slots": 0,
        "unfilled_slots": 0,
        "solve_time_ms": 0.0,
        "blackout_violations": 0,
        "avoidance_violations": 0,
        "same_weekend_doubles": 0,
        "weekend_double_violations": 0,
        "adjacent_weekend_repeats": 0,
        "rest_gaps_under_7d": 0,
        "preference_assignments": 0,
        "top_role_assignments": 0,
        "preferred_day_assignments": 0,
    }
    preference_score_sum = 0.0
    top_role_hits = 0
    preferred_day_hits = 0
    min_rest_gap_days = None
    assignments = defaultdict(int)
    diagnostic_counts = Counter()
    per_role = defaultdict(lambda: {"total_days": 0, "filled": 0})

    for chunk in chunks:
        metrics = chunk["metrics"]
        for key in (
            "days",
            "total_slots",
            "filled_slots",
            "unfilled_slots",
            "blackout_violations",
            "avoidance_violations",
            "same_weekend_doubles",
            "weekend_double_violations",
            "adjacent_weekend_repeats",
            "rest_gaps_under_7d",
            "preference_assignments",
            "top_role_assignments",
            "preferred_day_assignments",
        ):
            totals[key] += metrics[key]
        totals["solve_time_ms"] += chunk["solve_time_ms"]
        if metrics["preference_assignments"]:
            preference_score_sum += (
                metrics["preference_score"] * metrics["preference_assignments"]
            )
        if metrics["top_role_assignments"]:
            top_role_hits += (
                metrics["top_role_match_rate"] / 100.0 * metrics["top_role_assignments"]
            )
        if metrics["preferred_day_assignments"]:
            preferred_day_hits += (
                metrics["preferred_day_match_rate"]
                / 100.0
                * metrics["preferred_day_assignments"]
            )
        if metrics["min_rest_gap_days"] is not None:
            if min_rest_gap_days is None:
                min_rest_gap_days = metrics["min_rest_gap_days"]
            else:
                min_rest_gap_days = min(min_rest_gap_days, metrics["min_rest_gap_days"])
        for member_id, count in metrics["assignments_per_member"].items():
            assignments[int(member_id)] += count
        diagnostic_counts.update(metrics["empty_slot_diagnostic_counts"])
        for role, role_metrics in metrics["per_role"].items():
            per_role[role]["total_days"] += role_metrics["total_days"]
            per_role[role]["filled"] += role_metrics["filled"]

    totals["solve_time_ms"] = round(totals["solve_time_ms"], 2)
    totals["fill_rate"] = (
        round(100.0 * totals["filled_slots"] / totals["total_slots"], 2)
        if totals["total_slots"]
        else 0.0
    )
    totals["fairness_variance"] = round(_variance(assignments.values()), 4)
    totals["preference_score"] = (
        round(preference_score_sum / totals["preference_assignments"], 2)
        if totals["preference_assignments"]
        else 0.0
    )
    totals["top_role_match_rate"] = (
        round(100.0 * top_role_hits / totals["top_role_assignments"], 2)
        if totals["top_role_assignments"]
        else 0.0
    )
    totals["preferred_day_match_rate"] = (
        round(100.0 * preferred_day_hits / totals["preferred_day_assignments"], 2)
        if totals["preferred_day_assignments"]
        else 0.0
    )
    totals["min_rest_gap_days"] = min_rest_gap_days
    if schedule is not None:
        # Recompute over the complete season so gaps spanning chunk boundaries
        # (including a weekend split across chunks) are included.
        totals.update(_quality_metrics(schedule, roles, preferences, members))

    role_summary = {}
    for role, role_metrics in sorted(per_role.items()):
        total_days = role_metrics["total_days"]
        role_summary[role] = {
            "total_days": total_days,
            "filled": role_metrics["filled"],
            "fill_rate": (
                round(100.0 * role_metrics["filled"] / total_days, 2)
                if total_days
                else 0.0
            ),
        }

    return {
        "totals": totals,
        "per_role": role_summary,
        "empty_slot_diagnostic_counts": dict(sorted(diagnostic_counts.items())),
        "assignments_per_member": dict(sorted(assignments.items())),
    }


class Command(BaseCommand):
    help = "Run a full-season synthetic scheduling evaluation in two-month chunks"

    def add_arguments(self, parser):
        parser.add_argument(
            "--year", type=int, default=DEFAULT_START_DATE.year, help="Season year."
        )
        parser.add_argument(
            "--size",
            choices=sorted(DATASET_SIZES),
            default="medium",
            help="Synthetic dataset size (number of members).",
        )
        parser.add_argument(
            "--members", type=int, help="Explicit member count; overrides --size."
        )
        parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
        parser.add_argument("--username-prefix", default="dutydemo")
        parser.add_argument(
            "--chunk-months", type=int, default=2, help="Months per scheduling chunk."
        )
        parser.add_argument(
            "--scheduler",
            choices=("ortools", "legacy"),
            default="ortools",
            help=(
                "Scheduler to evaluate. Configures SiteConfiguration.use_ortools_scheduler "
                "inside the run so the flag is exercised without manual setup."
            ),
        )
        parser.add_argument(
            "--roles", help="Comma-separated role subset (default: all standard roles)."
        )
        parser.add_argument(
            "--keep-data",
            action="store_true",
            help="Retain generated members and assignments instead of rolling back.",
        )
        parser.add_argument(
            "--output", type=Path, help="Write the JSON report to this path as well."
        )
        parser.add_argument(
            "--json", action="store_true", help="Write only JSON to stdout."
        )

    @staticmethod
    def _parse_roles(value):
        if not value:
            return list(DEFAULT_ROLES)
        roles = [role.strip() for role in value.split(",") if role.strip()]
        invalid = [role for role in roles if role not in DEFAULT_ROLES]
        if invalid:
            raise CommandError(
                f"Invalid roles: {', '.join(invalid)}. "
                f"Valid roles are: {', '.join(DEFAULT_ROLES)}"
            )
        return roles

    @staticmethod
    def _configure_scheduler(scheduler):
        """Ensure a SiteConfiguration exists with the requested scheduler flag.

        Runs inside the evaluation transaction so any temporary configuration is
        rolled back with the synthetic data unless ``--keep-data`` is used.
        """
        config = SiteConfiguration.objects.first()
        if config is None:
            config = SiteConfiguration.objects.create(
                club_name="Scheduling Evaluation",
                domain_name="example.org",
                club_abbreviation="EVAL",
            )
        desired = scheduler == "ortools"
        # Force a year-round season so the evaluation covers the whole requested
        # window regardless of any pre-existing club configuration. SiteConfiguration
        # defaults to May-Oct, which would otherwise silently drop spring/fall
        # chunks. The transaction rolls this back unless --keep-data is used.
        changed = config.use_ortools_scheduler != desired
        if changed:
            config.use_ortools_scheduler = desired
        if config.operations_start_period or config.operations_end_period:
            config.operations_start_period = ""
            config.operations_end_period = ""
            changed = True
        if changed:
            config.save()
        return config

    @staticmethod
    def _persist(schedule, roles, prefix, year):
        member_ids = set(
            Member.objects.filter(username__startswith=f"{prefix}-").values_list(
                "pk", flat=True
            )
        )
        for entry in schedule:
            defaults = {
                "is_scheduled": True,
                "notes": f"Synthetic scheduling evaluation {year}",
            }
            defaults.update(
                {
                    f"{field}_id": None
                    for field in DutyAssignment.LEGACY_ROLE_TO_FIELD.values()
                }
            )
            for role in roles:
                field = DutyAssignment.LEGACY_ROLE_TO_FIELD.get(role)
                if field:
                    member_id = entry.get("slots", {}).get(role)
                    defaults[f"{field}_id"] = (
                        member_id if member_id in member_ids else None
                    )
            assignment, _ = DutyAssignment.objects.update_or_create(
                date=entry["date"], defaults=defaults
            )
            assignment.sync_role_rows_from_legacy_fields()

    def _new_avatar_files(self, username_prefix, pre_existing):
        """Avatar file paths written for members created during this run.

        Members that already carried the prefix before dataset generation
        (``pre_existing``) keep their avatar files even if the transaction
        rolls back, because their rows survive the rollback.
        """
        rows = (
            Member.objects.filter(username__startswith=f"{username_prefix}-")
            .exclude(profile_photo="")
            .exclude(profile_photo__isnull=True)
            .values_list("pk", "profile_photo")
        )
        return {profile_photo for pk, profile_photo in rows if pk not in pre_existing}

    def _delete_avatar_files(self, avatar_files):
        from django.core.files.storage import default_storage

        for path in sorted(avatar_files):
            try:
                default_storage.delete(path)
            except Exception:
                self.stderr.write(f"Warning: failed to delete avatar {path}")

    def handle(self, *args, **options):
        roles = self._parse_roles(options["roles"])
        start_date, end_date = season_window(options["year"])
        chunks = build_chunks(start_date, end_date, options["chunk_months"])

        clear_operational_season_cache()
        avatar_files: set[str] = set()
        try:
            report, avatar_files = self._evaluate(
                options, roles, start_date, end_date, chunks
            )
        finally:
            # Member.save() writes identicon avatars through default_storage
            # outside test mode. The rollback in _evaluate() discards the
            # synthetic member rows but not the files, so delete the avatars
            # this run created. Failures are cleaned up inside _evaluate(),
            # while its rows are still readable, leaving this set empty there.
            if not options["keep_data"]:
                self._delete_avatar_files(avatar_files)

        clear_operational_season_cache()
        self._write_report(report, options["json"])

    def _evaluate(self, options, roles, start_date, end_date, chunks):
        """Generate the dataset, schedule every chunk, and build the report.

        Runs inside a single transaction and returns ``(report, avatar_files)``
        where ``avatar_files`` lists the avatar files created for synthetic
        members when the data will be discarded; the caller deletes them after
        the rollback. Failures are cleaned up here, while the synthetic rows
        still exist, and then re-raised.
        """
        avatar_files: set[str] = set()
        with transaction.atomic():
            # Members that already carry the synthetic prefix before dataset
            # generation. Their rows survive a rollback, so their avatar files
            # must survive it too.
            pre_existing = set(
                Member.objects.filter(
                    username__startswith=f"{options['username_prefix']}-"
                ).values_list("pk", flat=True)
            )
            try:
                # Both schedulers pool every active member, but _persist()
                # only writes back IDs inside the synthetic namespace, so
                # assignments to foreign members would silently vanish and
                # later chunks would lose that workload history. Reject such
                # databases up front, before touching configuration or
                # generating data.
                foreign_active = (
                    Member.objects.filter(is_active=True)
                    .exclude(username__startswith=f"{options['username_prefix']}-")
                    .count()
                )
                if foreign_active:
                    raise CommandError(
                        f"{foreign_active} active member(s) exist outside the "
                        f"'{options['username_prefix']}-' synthetic namespace. "
                        "Evaluation schedules every active member, but only "
                        "synthetic assignments are persisted, so foreign "
                        "members' workload history would be lost between "
                        "chunks. Deactivate them or run against a database "
                        "without active members."
                    )
                config = self._configure_scheduler(options["scheduler"])
                use_ortools = config.use_ortools_scheduler
                call_command(
                    "generate_duty_dataset",
                    size=options["size"],
                    members=options["members"],
                    seed=options["seed"],
                    start_date=start_date,
                    end_date=end_date,
                    username_prefix=options["username_prefix"],
                    flush=True,
                    no_restrict_season=True,
                    stdout=self.stderr if options["json"] else self.stdout,
                )
                blackouts = {
                    (item["member_id"], item["date"])
                    for item in MemberBlackout.objects.filter(
                        date__gte=start_date, date__lte=end_date
                    ).values("member_id", "date")
                }
                avoidances = {
                    (item["member_id"], item["avoid_with_id"])
                    for item in DutyAvoidance.objects.values(
                        "member_id", "avoid_with_id"
                    )
                }
                preferences = {
                    pref.member_id: pref for pref in DutyPreference.objects.all()
                }
                members_by_id = {
                    member.id: member
                    for member in Member.objects.filter(
                        username__startswith=f"{options['username_prefix']}-"
                    )
                }
                pairings = set(
                    DutyPairing.objects.filter(
                        member_id__in=members_by_id,
                        pair_with_id__in=members_by_id,
                    ).values_list("member_id", "pair_with_id")
                )

                chunk_reports = []
                season_schedule = []
                for chunk_start, chunk_end in chunks:
                    started = time.perf_counter()
                    schedule = generate_roster(
                        start_date=chunk_start, end_date=chunk_end, roles=roles
                    )
                    season_schedule.extend(schedule)
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    self._persist(
                        schedule,
                        roles,
                        options["username_prefix"],
                        options["year"],
                    )
                    chunk_reports.append(
                        {
                            "label": (
                                f"{chunk_start.isoformat()}.."
                                f"{chunk_end.isoformat()}"
                            ),
                            "start": chunk_start.isoformat(),
                            "end": chunk_end.isoformat(),
                            "solve_time_ms": round(elapsed_ms, 2),
                            "schedule": serialize_schedule(schedule, roles),
                            "metrics": calculate_metrics(
                                schedule,
                                roles,
                                blackouts,
                                avoidances,
                                preferences=preferences,
                                members=members_by_id,
                            ),
                        }
                    )

                dataset_members = Member.objects.filter(
                    username__startswith=f"{options['username_prefix']}-"
                ).count()
                report = {
                    "year": options["year"],
                    "window": {
                        "start": start_date.isoformat(),
                        "end": end_date.isoformat(),
                    },
                    "chunk_months": options["chunk_months"],
                    "scheduler_flag": "ortools" if use_ortools else "legacy",
                    "dataset": {
                        "size_label": (
                            options["size"] if not options["members"] else "custom"
                        ),
                        "members": dataset_members,
                        "seed": options["seed"],
                        "username_prefix": options["username_prefix"],
                    },
                    "keep_data": options["keep_data"],
                    "summary": summarize(
                        chunk_reports,
                        season_schedule,
                        roles,
                        preferences,
                        members_by_id,
                    ),
                    "chunks": chunk_reports,
                }
                report["summary"].update(
                    _season_preference_metrics(
                        season_schedule, roles, preferences, members_by_id, pairings
                    )
                )
                if options["output"]:
                    Path(options["output"]).write_text(
                        json.dumps(report, indent=2) + "\n"
                    )
                if not options["keep_data"]:
                    avatar_files = self._new_avatar_files(
                        options["username_prefix"], pre_existing
                    )
                    transaction.set_rollback(True)
                return report, avatar_files
            except BaseException:
                # This handler runs before the transaction rolls back, so
                # the synthetic rows created by this run are still readable;
                # collect and delete their avatar files before the rollback
                # discards the rows and hides the paths.
                if not options["keep_data"]:
                    try:
                        self._delete_avatar_files(
                            self._new_avatar_files(
                                options["username_prefix"], pre_existing
                            )
                        )
                    except Exception:
                        self.stderr.write(
                            "Warning: failed to clean up avatar files after "
                            "a failed evaluation run."
                        )
                raise

    def _write_report(self, report, json_mode):
        if json_mode:
            self.stdout.write(json.dumps(report, indent=2))
            return

        totals = report["summary"]["totals"]
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Duty scheduling evaluation for {report['year']} "
                f"({totals['chunks']} chunks of {report['chunk_months']} month(s))"
            )
        )
        self.stdout.write(
            f"Window: {report['window']['start']} .. {report['window']['end']}"
        )
        self.stdout.write(f"Scheduler flag: {report['scheduler_flag']}")
        self.stdout.write(
            f"Dataset: {report['dataset']['members']} members, "
            f"seed {report['dataset']['seed']}, prefix "
            f"'{report['dataset']['username_prefix']}-'"
        )
        self.stdout.write("")
        self.stdout.write(
            "  Chunk                       Days  Filled/Total   Fill   Time"
        )
        for chunk in report["chunks"]:
            metrics = chunk["metrics"]
            self.stdout.write(
                f"  {chunk['label']:<26} {metrics['days']:>4}  "
                f"{metrics['filled_slots']:>6}/{metrics['total_slots']:<6}  "
                f"{metrics['fill_rate']:>5.1f}%  {chunk['solve_time_ms']:>8.2f}ms"
            )
        self.stdout.write("")
        self.stdout.write(
            f"  Total fill: {totals['filled_slots']}/{totals['total_slots']} "
            f"({totals['fill_rate']:.1f}%)"
        )
        self.stdout.write(f"  Solve time: {totals['solve_time_ms']:.2f}ms")
        self.stdout.write(
            f"  Fairness variance: {totals['fairness_variance']:.4f}  "
            f"Blackout violations: {totals['blackout_violations']}  "
            f"Avoidance violations: {totals['avoidance_violations']}"
        )
        self.stdout.write(
            f"  Preference score: {totals['preference_score']:.1f}  "
            f"Top-role match: {totals['top_role_match_rate']:.1f}%  "
            f"Preferred-day match: {totals['preferred_day_match_rate']:.1f}%"
        )
        self.stdout.write(
            f"  Same-weekend doubles: {totals['same_weekend_doubles']} "
            f"(violations {totals['weekend_double_violations']})  "
            f"Adjacent-weekend repeats: {totals['adjacent_weekend_repeats']}  "
            f"Min rest gap: {totals['min_rest_gap_days']}d  "
            f"Gaps<7d: {totals['rest_gaps_under_7d']}"
        )
        pairing = report["summary"]["pairing"]
        mix = report["summary"]["role_mix"]
        self.stdout.write(
            f"  Pair alignment: {pairing['aligned_days']}/"
            f"{pairing['possible_aligned_days']} "
            f"(compatible pairs: {pairing['compatible_alignment_rate']}%)  "
            f"Role-mix deviation: {mix['deviation_rate']}% "
            f"({mix['assignments']} assignments)"
        )
        reasons = report["summary"]["empty_slot_diagnostic_counts"]
        if reasons:
            self.stdout.write(f"  Unfilled slot reasons: {reasons}")
        self.stdout.write(
            "  Data: "
            + ("kept" if report["keep_data"] else "discarded (use --keep-data to keep)")
        )
        self.stdout.write("")
