"""
Generate synthetic duty-roster datasets for local experimentation.

Creates members, duty role assignments, and a representative sampling of every
scheduling constraint the roster generators understand, so the scheduling code
can be exercised against realistic data without touching real member records.

Usage::

    python manage.py generate_duty_dataset --size small
    python manage.py generate_duty_dataset --size large --seed 1234
    python manage.py generate_duty_dataset --size medium --flush

All generated rows are namespaced by ``--username-prefix`` so they can be
removed later with ``--flush`` without affecting real data.
"""

import random
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from duty_roster.models import (
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    MemberBlackout,
)
from members.models import Member

# ---------------------------------------------------------------------------
# Dataset shape
# ---------------------------------------------------------------------------

DATASET_SIZES = {"small": 40, "medium": 70, "large": 100}

DEFAULT_START_DATE = date(2027, 3, 1)
DEFAULT_END_DATE = date(2027, 12, 15)
DEFAULT_SEED = 20270301

# Month names for deriving operational-season period strings from the
# requested date range. Written out to stay locale-independent.
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def season_periods_for_range(start_date, end_date):
    """Operational-season period strings covering the requested range.

    The roster generators drop weekend dates outside the configured season,
    so a generated dataset would be silently unschedulable unless the season
    covers the range. Within one calendar year the range is covered by
    deriving first/last-weekend periods; a range spanning multiple years
    cannot be expressed (season bounds are evaluated per year), so both
    periods are cleared, which makes every date operational.
    """
    if start_date.year == end_date.year:
        return (
            f"First weekend of {MONTH_NAMES[start_date.month - 1]}",
            f"Last weekend of {MONTH_NAMES[end_date.month - 1]}",
        )
    return "", ""


# Pilot-role buckets. ``no_pilot_role`` is the remainder after the three
# requested buckets are carved out (20 + 20 + 8 = 48%).
PILOT_BUCKET_WEIGHTS = {
    "tow_only": 0.20,
    "instructor_only": 0.20,
    "tow_and_instructor": 0.08,
}
PILOT_BUCKET_NONE_WEIGHT = 0.52

# DO and ADO are assigned independently of the pilot buckets, so members can
# be (and realistically often are) both a duty officer and something else.
DO_WEIGHT = 0.34
ADO_WEIGHT = 0.34

# Share of the roster carrying each individual constraint.
CONSTRAINT_WEIGHTS = {
    "avoid_with": 0.05,
    "pair_with": 0.10,
    "preferred_day": 0.20,
    "max_assignments": 0.10,
    "duty_percentages": 0.10,
    "allow_weekend_double": 0.05,
}

# Blackout profiles. "light" is the requested 1-2 dates/month average;
# "sparse" members only occasionally block a weekend; "none" and "heavy" are
# the requested handfuls at each extreme.
BLACKOUT_PROFILE_WEIGHTS = {
    "light": 0.75,
    "sparse": 0.15,
    "none": 0.05,
    "heavy": 0.05,
}
# Keep the "handful" profiles populated even in the smallest dataset.
MIN_PROFILE_COUNT = 2

PERCENT_FIELDS_BY_ROLE = {
    "instructor": "instructor_percent",
    "duty_officer": "duty_officer_percent",
    "assistant_duty_officer": "ado_percent",
    "towpilot": "towpilot_percent",
}

MEMBER_ROLE_FIELDS = {
    "instructor": "instructor",
    "duty_officer": "duty_officer",
    "assistant_duty_officer": "assistant_duty_officer",
    "towpilot": "towpilot",
}

# Members flagged as instructors need the fields the UI and billing rely on.
RATING_BY_BUCKET = {
    "tow_only": ("private", "commercial"),
    "instructor_only": ("commercial",),
    "tow_and_instructor": ("commercial",),
    "no_pilot_role": ("none", "student", "sport", "transition", "private"),
}

# Non-default values for max_assignments_per_month. The model default is 2.00,
# so it is excluded to keep "custom" meaningfully custom.
CUSTOM_MAX_ASSIGNMENTS = ("0.50", "1.00", "1.50", "2.50", "3.00", "4.00")

BLACKOUT_NOTES = (
    "Out of town",
    "Work commitment",
    "Family event",
    "Medical appointment",
    "Away at the regatta",
    "Travelling",
    "Kids' sporting event",
    "Unavailable",
)

STREET_NAMES = (
    "Ridge",
    "Meadow",
    "Cedar",
    "Birch",
    "Willow",
    "Sunset",
    "Highland",
    "Lakeshore",
    "Sycamore",
    "Orchard",
    "Quail",
    "Falcon",
    "Aspen",
    "Juniper",
)
STREET_TYPES = ("Rd", "Ln", "Ct", "Way", "Ave")

CITIES = (
    ("Springfield", "IL", "62701"),
    ("Madison", "WI", "53703"),
    ("Galesburg", "IL", "61401"),
    ("Urbana", "OH", "43078"),
    ("Tempe", "AZ", "85281"),
    ("Wichita", "KS", "67202"),
    ("Lancaster", "PA", "17601"),
    ("Boulder", "CO", "80301"),
)

FIRST_NAMES = (
    "Alex",
    "Avery",
    "Bailey",
    "Blake",
    "Cameron",
    "Casey",
    "Charlie",
    "Dana",
    "Devon",
    "Drew",
    "Ellis",
    "Emerson",
    "Frankie",
    "Gale",
    "Harper",
    "Hayden",
    "Jamie",
    "Jordan",
    "Kai",
    "Kendall",
    "Lee",
    "Logan",
    "Marley",
    "Morgan",
    "Noel",
    "Parker",
    "Quinn",
    "Reese",
    "Riley",
    "Robin",
    "Sam",
    "Sage",
    "Shannon",
    "Skyler",
    "Tatum",
    "Taylor",
    "Terry",
    "Tracy",
    "Val",
    "Winter",
)

LAST_NAMES = (
    "Alder",
    "Bellamy",
    "Calloway",
    "Delacroix",
    "Donnelly",
    "Eastman",
    "Ellsworth",
    "Forsythe",
    "Granger",
    "Hollis",
    "Ingram",
    "Jarvis",
    "Kessler",
    "Lockhart",
    "Mercer",
    "Norwood",
    "Ostrander",
    "Prescott",
    "Quimby",
    "Rafferty",
    "Sinclair",
    "Thatcher",
    "Underwood",
    "Vandermeer",
    "Whitfield",
    "Yardley",
    "Zimmer",
    "Ashford",
    "Corrigan",
    "Pennington",
)


def apportion(total, weights, minimums=None):
    """Split ``total`` across ``weights`` keys, preserving the sum exactly.

    Uses the largest-remainder method so proportions land on whole members
    without drifting off the requested ratios.
    """
    minimums = minimums or {}
    weight_total = sum(weights.values())
    exact = {key: total * weight / weight_total for key, weight in weights.items()}

    counts = {}
    for key, value in exact.items():
        floor = max(int(value), minimums.get(key, 0))
        counts[key] = floor

    # Pull back from the least-committed buckets if minimums overshot.
    while sum(counts.values()) > total:
        shrinkable = sorted(
            (key for key in counts if counts[key] > minimums.get(key, 0)),
            key=lambda key: (-(exact[key] - counts[key]), key),
        )
        if not shrinkable:
            break
        counts[shrinkable[0]] -= 1

    # Hand out whatever is left to the largest fractional remainders.
    order = sorted(weights, key=lambda key: (-(exact[key] - counts[key]), key))
    index = 0
    while sum(counts.values()) < total:
        key = order[index % len(order)]
        if counts[key] >= minimums.get(key, 0):
            counts[key] += 1
        index += 1
        if index > len(order) * (total + 1):  # pragma: no cover - safety valve
            break

    return counts


def proportional_count(total, fraction):
    """Whole-member count for one *independent* share of the roster.

    Unlike :func:`apportion`, this does not renormalize the weights, so each
    constraint can be targeted separately and members may carry several at once.
    Rounds half up.
    """
    return int(total * fraction + 0.5)


def weekend_groups(start_date, end_date):
    """Return [(saturday, sunday), ...] for every weekend touching the range.

    Saturdays outside the range but paired with an in-range Sunday (and vice
    versa) are preserved so a member can block just one side of a boundary
    weekend.
    """
    groups = []
    cursor = start_date - timedelta(days=start_date.weekday() + 2)
    if cursor < start_date:
        cursor += timedelta(days=7)

    while cursor <= end_date:
        sunday = cursor + timedelta(days=1)
        if sunday >= start_date:
            groups.append((cursor, sunday))
        cursor += timedelta(days=7)
    return groups


def months_in_range(start_date, end_date):
    months = []
    year, month = start_date.year, start_date.month
    while (year, month) <= (end_date.year, end_date.month):
        months.append((year, month))
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return months


class Command(BaseCommand):
    help = "Generate a synthetic duty-roster dataset for local experimentation"

    def add_arguments(self, parser):
        parser.add_argument(
            "--size",
            choices=sorted(DATASET_SIZES),
            help="Dataset size (number of members).",
        )
        parser.add_argument(
            "--members",
            type=int,
            help="Explicit member count; overrides --size.",
        )
        parser.add_argument(
            "--start-date",
            type=date.fromisoformat,
            default=DEFAULT_START_DATE,
            help=f"Inclusive range start (default {DEFAULT_START_DATE.isoformat()}).",
        )
        parser.add_argument(
            "--end-date",
            type=date.fromisoformat,
            default=DEFAULT_END_DATE,
            help=f"Inclusive range end (default {DEFAULT_END_DATE.isoformat()}).",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=DEFAULT_SEED,
            help=f"RNG seed for reproducible output (default {DEFAULT_SEED}).",
        )
        parser.add_argument(
            "--username-prefix",
            default="dutydemo",
            help="Username namespace; also what --flush matches on.",
        )
        parser.add_argument(
            "--flush",
            action="store_true",
            help="Delete existing members under the username prefix first.",
        )
        parser.add_argument(
            "--no-restrict-season",
            action="store_true",
            help=(
                "Leave SiteConfiguration operational season untouched instead of "
                "widening it to cover the requested date range."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
        )

    # -- helpers ----------------------------------------------------------

    def _resolve_size(self, options):
        if options["members"]:
            if options["members"] < 4:
                raise CommandError("--members must be at least 4")
            return options["members"], "custom"
        size = options["size"]
        if not size:
            raise CommandError("Provide --size or --members")
        return DATASET_SIZES[size], size

    def _build_names(self, rng, count):
        combos = [(first, last) for first in FIRST_NAMES for last in LAST_NAMES]
        if count > len(combos):  # pragma: no cover - pools are comfortably large
            raise CommandError("Name pool exhausted; add more names.")
        return rng.sample(combos, count)

    def _phone(self, rng):
        return (
            f"{rng.randint(200, 989)}-{rng.randint(200, 989)}-{rng.randint(1000, 9999)}"
        )

    def _create_member(self, index, first, last, bucket, prefix, rng):
        """Build an unsaved Member. Persistence happens later, in one pass."""
        username = f"{prefix}-{index:03d}"
        city, state, zip_code = rng.choice(CITIES)
        street = (
            f"{rng.randint(10, 9899)} {rng.choice(STREET_NAMES)} "
            f"{rng.choice(STREET_TYPES)}"
        )
        is_instructor = bucket in ("instructor_only", "tow_and_instructor")

        member = Member(
            username=username,
            first_name=first,
            last_name=last,
            email=f"{username}@example.invalid",
            phone=self._phone(rng),
            mobile_phone=self._phone(rng),
            emergency_contact=f"{rng.choice(FIRST_NAMES)} {last} {self._phone(rng)}",
            membership_status="Full Member",
            date_joined=timezone.now() - timedelta(days=rng.randint(30, 3600)),
            address=street,
            city=city,
            state_code=state,
            zip_code=zip_code,
            country="US",
            glider_rating=rng.choice(RATING_BY_BUCKET[bucket]),
            instructor=bucket in ("instructor_only", "tow_and_instructor"),
            towpilot=bucket in ("tow_only", "tow_and_instructor"),
            public_notes="Synthetic duty scheduling test record.",
        )
        if is_instructor:
            member.pilot_certificate_number = f"FA{rng.randint(10_000_000, 99_999_999)}"
            member.private_glider_checkride_date = date(2016, 1, 1) + timedelta(
                days=rng.randint(0, 3000)
            )
        member.set_unusable_password()
        return member

    def _assign_roles(self, members, buckets, rng):
        """Set DO/ADO flags to hit the requested proportions exactly.

        Every member without a pilot role must land a DO or ADO slot, otherwise
        they are unschedulable. Because the DO + ADO quota (68%) always exceeds
        the pilot-less share of the roster (52%), the quota is filled by covering
        the pilot-less members first and then topping up from the
        pilot-qualified ones. That keeps the counts on target instead of
        overshooting the way a post-hoc promotion would.
        """
        count = len(members)
        do_quota = proportional_count(count, DO_WEIGHT)
        ado_quota = proportional_count(count, ADO_WEIGHT)

        pilot_qualified = [
            m
            for m, bucket in zip(members, buckets, strict=True)
            if bucket != "no_pilot_role"
        ]
        # Shuffled so which specific members become DO/ADO is seed-dependent.
        uncovered = [
            m
            for m, bucket in zip(members, buckets, strict=True)
            if bucket == "no_pilot_role"
        ]
        rng.shuffle(uncovered)

        do_surplus = uncovered[:do_quota]
        ado_from_uncovered = uncovered[do_quota : do_quota + ado_quota]

        do_top_up = rng.sample(pilot_qualified, max(0, do_quota - len(do_surplus)))
        ado_top_up = rng.sample(
            pilot_qualified,
            max(0, ado_quota - len(ado_from_uncovered)),
        )

        for member in do_surplus + do_top_up:
            member.duty_officer = True
        for member in ado_from_uncovered + ado_top_up:
            member.assistant_duty_officer = True

        # Safety net: should never trigger given the quota math above.
        orphans = [m for m in members if not self._eligible_roles(m)]
        if orphans:
            raise CommandError(
                f"{len(orphans)} member(s) ended up with no duty role; "
                "please report this as a bug."
            )

        return (
            sum(1 for m in members if m.duty_officer),
            sum(1 for m in members if m.assistant_duty_officer),
        )

    def _eligible_roles(self, member):
        return [
            role for role, field in MEMBER_ROLE_FIELDS.items() if getattr(member, field)
        ]

    # -- preference constraints -------------------------------------------

    def _build_preferences(self, members, rng):
        count = len(members)
        # Constraints are independent: the same member may carry a preferred day
        # *and* custom percentages, so each share is counted separately.
        targets = {
            key: proportional_count(count, weight)
            for key, weight in CONSTRAINT_WEIGHTS.items()
        }

        by_index = list(range(count))
        rng.shuffle(by_index)

        chosen = {}
        cursor = 0
        for key, n in targets.items():
            chosen[key] = by_index[cursor : cursor + n]
            cursor += n

        # Exercise role splits on qualified multi-role members whenever possible.
        # A purely random sample often contains only single-role members and
        # cannot reveal whether the scheduler honors a requested mix.
        n = targets["duty_percentages"]
        multi_role = [i for i in by_index if len(self._eligible_roles(members[i])) > 1]
        multi_role_set = set(multi_role)
        single_role = [i for i in by_index if i not in multi_role_set]
        chosen["duty_percentages"] = (multi_role + single_role)[:n]

        prefs = [self._default_preference() for _ in members]

        for idx in chosen["preferred_day"]:
            prefs[idx]["preferred_day"] = rng.choice(("sat", "sun"))

        for idx in chosen["max_assignments"]:
            prefs[idx]["max_assignments_per_month"] = Decimal(
                rng.choice(CUSTOM_MAX_ASSIGNMENTS)
            )

        for idx in chosen["allow_weekend_double"]:
            prefs[idx]["allow_weekend_double"] = True

        for idx in chosen["duty_percentages"]:
            roles = self._eligible_roles(members[idx])
            if not roles:  # pragma: no cover - roles are guaranteed non-empty
                continue
            values = self._roll_percentages(roles, rng)
            for role, value in values.items():
                prefs[idx][PERCENT_FIELDS_BY_ROLE[role]] = value
            prefs[idx]["comment"] = "Prefers {} duties.".format(
                ", ".join(
                    sorted(
                        role.replace("_", " ")
                        for role, value in values.items()
                        if value > 0
                    )
                )
            )

        return prefs, targets

    @staticmethod
    def _default_preference():
        """DutyPreference field values matching the model defaults."""
        return {
            "preferred_day": "",
            "comment": None,
            "max_assignments_per_month": Decimal("2.00"),
            "allow_weekend_double": False,
            **{field: 0 for field in PERCENT_FIELDS_BY_ROLE.values()},
        }

    def _roll_percentages(self, roles, rng):
        """Return {role: percent} expressing a meaningful custom weighting.

        Shapes produced:
          * ``skip``   - one role weighted to 0 (member opts out of that duty)
          * ``skewed`` - all roles positive but strongly unequal
          * ``even``   - equal split across the member's roles
        """
        shape = rng.choices(["skip", "skewed", "even"], weights=[0.25, 0.45, 0.30])[0]
        roles = list(roles)
        if shape == "even":
            share = 100 // len(roles)
            values = {role: share for role in roles}
            values[roles[-1]] += 100 - share * len(roles)
            return values

        if shape == "skip" and len(roles) > 1:
            excluded = rng.choice(roles)
            remaining = [role for role in roles if role != excluded]
            share = 100 // len(remaining)
            values = {role: share for role in remaining}
            values[remaining[-1]] += 100 - share * len(remaining)
            values[excluded] = 0
            return values

        if len(roles) == 1:
            return {roles[0]: 100}
        weights = sorted((rng.randint(10, 100) for _ in roles), reverse=True)
        total = sum(weights)
        values = {
            role: max(1, 100 * weight // total)
            for role, weight in zip(roles, weights, strict=True)
        }
        values[roles[0]] += 100 - sum(values.values())
        return values

    # -- relational constraints -------------------------------------------

    def _build_relational(self, count, rng, avoid_count, pair_count):
        """Choose symmetric avoid-with / pair-with edges as member index pairs.

        Both schedulers treat these rows as undirected, so only one row is
        written per edge. Avoidance edges are kept mutually exclusive with
        pairing edges on the same two members, and neither may be a self-edge.
        """
        edges = {"avoid": [], "pair": []}
        used = set()

        def choose_partner(index):
            candidates = [
                other
                for other in range(count)
                if other != index and (min(index, other), max(index, other)) not in used
            ]
            if not candidates:
                return None
            partner = rng.choice(candidates)
            used.add((min(index, partner), max(index, partner)))
            return partner

        for index in rng.sample(range(count), avoid_count):
            partner = choose_partner(index)
            if partner is not None:
                edges["avoid"].append((index, partner))

        for index in rng.sample(range(count), pair_count):
            partner = choose_partner(index)
            if partner is not None:
                edges["pair"].append((index, partner))

        return edges

    # -- blackouts --------------------------------------------------------

    @staticmethod
    def _month_days(by_month, month):
        """All in-range days for a month, grouped by their Saturday anchor.

        A month may hold only the Sunday side of a weekend when the range
        starts mid-weekend (e.g. 2026-03-01, a Sunday whose Saturday falls
        in February), so anchors are derived from Sundays too. Anchors
        outside the requested range are harmless: _build_blackouts drops
        days outside the range.
        """
        entries = by_month.get(month, [])
        weekends = {day for day in entries if day.weekday() == 5}
        weekends.update(
            day - timedelta(days=1) for day in entries if day.weekday() == 6
        )
        return entries, sorted(weekends)

    def _roll_light_blackouts(self, groups, months, rng):
        """~1-2 blocked dates per month, sometimes long weekend runs."""
        by_month = {}
        for group in groups:
            for day in group:
                by_month.setdefault((day.year, day.month), []).append(day)

        blocked = set()
        for month in months:
            if rng.random() < 0.15:
                continue
            entries, weekends = self._month_days(by_month, month)
            if not entries:
                continue
            roll = rng.random()
            if roll < 0.70:
                # Single day: only one side of one weekend.
                blocked.add(rng.choice(entries))
            elif roll < 0.90:
                # Whole weekend.
                saturday = rng.choice(weekends)
                blocked.update((saturday, saturday + timedelta(days=1)))
            else:
                # Occasional 2-3 weekend run.
                self._block_run(weekends, rng, blocked, rng.choice((2, 3)))
        return blocked

    def _roll_sparse_blackouts(self, groups, months, rng):
        """Occasional single weekend, roughly one month in four."""
        by_month = {}
        for group in groups:
            for day in group:
                by_month.setdefault((day.year, day.month), []).append(day)

        blocked = set()
        for month in months:
            if rng.random() >= 0.25:
                continue
            entries, _weekends = self._month_days(by_month, month)
            if entries:
                blocked.add(rng.choice(entries))
        return blocked

    def _roll_heavy_blackouts(self, groups, months, rng):
        """Very restrictive: most weekends gone, including multi-weekend runs."""
        by_month = {}
        for group in groups:
            for day in group:
                by_month.setdefault((day.year, day.month), []).append(day)

        blocked = set()
        for month in months:
            _entries, weekends = self._month_days(by_month, month)
            if not weekends:
                continue
            # Block 3-4 weekends per month, often as consecutive stretches.
            for _ in range(rng.randint(3, 4)):
                self._block_run(weekends, rng, blocked, rng.choice((1, 1, 2, 2, 3, 4)))
        return blocked

    @staticmethod
    def _block_run(weekends, rng, blocked, run_length):
        start = rng.randrange(len(weekends))
        for offset in range(run_length):
            index = start + offset
            if index >= len(weekends):
                break
            saturday = weekends[index]
            blocked.add(saturday)
            blocked.add(saturday + timedelta(days=1))

    def _build_blackouts(self, count, rng, start_date, end_date):
        """Choose blackout dates per member, as [(member_index, date, note), ...]."""
        groups = weekend_groups(start_date, end_date)
        months = months_in_range(start_date, end_date)

        weights = dict(BLACKOUT_PROFILE_WEIGHTS)
        profile_counts = apportion(
            count,
            weights,
            minimums={
                key: min(MIN_PROFILE_COUNT, count // 4) for key in ("none", "heavy")
            },
        )
        profiles = [profile for profile, n in profile_counts.items() for _ in range(n)]
        rng.shuffle(profiles)

        rows = []
        for index, profile in zip(range(count), profiles, strict=True):
            if profile == "light":
                blocked = self._roll_light_blackouts(groups, months, rng)
            elif profile == "sparse":
                blocked = self._roll_sparse_blackouts(groups, months, rng)
            elif profile == "heavy":
                blocked = self._roll_heavy_blackouts(groups, months, rng)
            else:
                blocked = set()

            for day in sorted(day for day in blocked if start_date <= day <= end_date):
                rows.append((index, day, rng.choice(BLACKOUT_NOTES)))

        return rows, profile_counts

    # -- site configuration ----------------------------------------------

    def _restrict_season(self, start_date, end_date):
        from duty_roster.roster_generator import clear_operational_season_cache
        from siteconfig.models import SiteConfiguration

        if not self._restrict:
            return None

        config = SiteConfiguration.objects.filter(pk=1).first()
        if config is None:
            # SiteConfiguration requires real club identity fields, which are
            # out of scope for demo data. Skip rather than fabricate them.
            self.stdout.write(
                self.style.WARNING(
                    "No SiteConfiguration found; operational season left alone. "
                    "Roster generation will use whatever season is configured."
                )
            )
            return None

        start_period, end_period = season_periods_for_range(start_date, end_date)
        changed = False
        if config.operations_start_period != start_period:
            config.operations_start_period = start_period
            changed = True
        if config.operations_end_period != end_period:
            config.operations_end_period = end_period
            changed = True
        if changed:
            config.save()
            # Season bounds are cached per year; drop stale entries so
            # in-process callers (call_command) see the new season.
            clear_operational_season_cache()
            if start_period or end_period:
                return f"Operational season set to '{start_period}' .. '{end_period}'"
            return (
                "Operational season cleared: the requested range spans "
                "multiple calendar years, so every date is operational"
            )
        return None

    # -- entry point ------------------------------------------------------

    @transaction.atomic
    def handle(self, *args, **options):
        count, size_label = self._resolve_size(options)
        start_date = options["start_date"]
        end_date = options["end_date"]
        prefix = options["username_prefix"]
        dry_run = options["dry_run"]
        self._restrict = not options["no_restrict_season"]

        if start_date > end_date:
            raise CommandError("--start-date must not be after --end-date")

        if dry_run and options["flush"]:
            existing = Member.objects.filter(username__startswith=f"{prefix}-").count()
            self.stdout.write(
                self.style.WARNING(
                    f"Dry run: would delete {existing} member row(s) "
                    f"for prefix '{prefix}-'"
                )
            )

        rng = random.Random(f"{options['seed']}:{size_label}:{count}")

        # --- build the entire dataset in memory first ------------------------
        names = self._build_names(rng, count)
        bucket_counts = apportion(
            count,
            {
                **PILOT_BUCKET_WEIGHTS,
                "no_pilot_role": PILOT_BUCKET_NONE_WEIGHT,
            },
        )
        bucket_sequence = [
            bucket for bucket, n in bucket_counts.items() for _ in range(n)
        ]
        rng.shuffle(bucket_sequence)

        members = [
            self._create_member(index, first, last, bucket, prefix, rng)
            for index, ((first, last), bucket) in enumerate(
                zip(names, bucket_sequence, strict=True), start=1
            )
        ]

        do_count, ado_count = self._assign_roles(members, bucket_sequence, rng)
        prefs, targets = self._build_preferences(members, rng)
        edges = self._build_relational(
            count, rng, targets["avoid_with"], targets["pair_with"]
        )
        blackout_rows, profile_counts = self._build_blackouts(
            count, rng, start_date, end_date
        )

        summary = {
            "size_label": size_label,
            "count": count,
            "roles": {
                **bucket_counts,
                "duty_officer": do_count,
                "assistant_duty_officer": ado_count,
            },
            "constraints": self._plan_constraint_counts(prefs, edges),
            "blackout_profiles": profile_counts,
            "blackout_rows": len(blackout_rows),
            "start_date": start_date,
            "end_date": end_date,
            "prefix": prefix,
            "dry_run": dry_run,
        }

        if dry_run:
            # Nothing above this line has touched the database.
            self._report(summary)
            return

        if options["flush"]:
            self._flush(prefix)
        self._persist(members, prefs, edges, blackout_rows)
        summary["season_message"] = self._restrict_season(start_date, end_date)
        self._report(summary)

    def _persist(self, members, prefs, edges, blackout_rows):
        """Write a fully-built in-memory plan to the database."""
        for member in members:
            member.save()

        for member, values in zip(members, prefs, strict=True):
            pref, _ = DutyPreference.objects.get_or_create(member=member)
            for field, value in values.items():
                setattr(pref, field, value)
            pref.save()

        for index, partner in edges["avoid"]:
            DutyAvoidance.objects.get_or_create(
                member=members[index], avoid_with=members[partner]
            )
        for index, partner in edges["pair"]:
            DutyPairing.objects.get_or_create(
                member=members[index], pair_with=members[partner]
            )

        MemberBlackout.objects.bulk_create(
            [
                MemberBlackout(member=members[index], date=day, note=note)
                for index, day, note in blackout_rows
            ],
            ignore_conflicts=True,
        )

    def _flush(self, prefix):
        queryset = Member.objects.filter(username__startswith=f"{prefix}-")
        deleted, _ = queryset.delete()
        self.stdout.write(
            self.style.WARNING(f"Flushed {deleted} rows for prefix '{prefix}-'")
        )

    @staticmethod
    def _plan_constraint_counts(prefs, edges):
        """Count constraints straight off the in-memory plan."""
        percent_fields = list(PERCENT_FIELDS_BY_ROLE.values())
        return {
            "avoid_with": len(edges["avoid"]),
            "pair_with": len(edges["pair"]),
            "preferred_day": sum(
                1 for p in prefs if p["preferred_day"] in ("sat", "sun")
            ),
            "max_assignments": sum(
                1 for p in prefs if p["max_assignments_per_month"] != Decimal("2.00")
            ),
            "duty_percentages": sum(
                1 for p in prefs if any(p[field] for field in percent_fields)
            ),
            "allow_weekend_double": sum(1 for p in prefs if p["allow_weekend_double"]),
        }

    def _report(self, summary):
        count = summary["count"]
        prefix = summary["prefix"]
        dry_run = summary.get("dry_run", False)

        def pct(n):
            return f"{100.0 * n / count:.0f}%"

        verb = "Would generate" if dry_run else "Generated"
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"{verb} {summary['size_label']} dataset: {count} members "
                f"({prefix}-001 .. {prefix}-{count:03d})"
            )
        )
        self.stdout.write(f"  Window: {summary['start_date']} .. {summary['end_date']}")
        self.stdout.write("")
        self.stdout.write("  Roles")
        for role, n in sorted(summary["roles"].items()):
            self.stdout.write(f"    {role:<22} {n:>3}  {pct(n)}")
        self.stdout.write("")
        self.stdout.write("  Constraints")
        for key, n in sorted(summary["constraints"].items()):
            self.stdout.write(f"    {key:<22} {n:>3}  {pct(n)}")
        self.stdout.write("")
        self.stdout.write("  Blackouts")
        for profile, n in sorted(summary["blackout_profiles"].items()):
            self.stdout.write(f"    {profile:<22} {n:>3}  {pct(n)}")
        self.stdout.write(
            f"    {'MemberBlackout rows':<22} {summary['blackout_rows']:>3}"
        )
        if summary.get("season_message"):
            self.stdout.write("")
            self.stdout.write(f"  {summary['season_message']}")
        self.stdout.write("")
