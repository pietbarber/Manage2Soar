"""Duty roster generation: the scheduler entry point and the legacy algorithm.

``generate_roster`` is the entry point. It reads
``SiteConfiguration.use_ortools_scheduler`` and, when that is set, calls
``duty_roster.ortools_scheduler.generate_roster_ortools``; if that raises it
logs the error and falls back to the legacy scheduler in this module.
``generate_roster_legacy`` runs the legacy scheduler directly. The result is a
list of dicts with ``date``, ``slots`` (role to member id or ``None``) and
``diagnostics``. Nothing in this module writes ``DutyAssignment`` rows;
``duty_roster.views.propose_roster`` keeps the result as a draft and publishes
it.

The legacy scheduler takes the Saturdays and Sundays of the range that are
inside the operational season and not in ``exclude_dates``, fills roles in
order of scarcity, and picks each member with ``random.choices``, weighted by
the member's role percentage and tripled for a ``DutyPairing`` with someone
already on that day, so two runs can give different rosters. Eligibility takes
into account, among other things, blackouts, avoidances, ``dont_schedule`` and
``scheduling_suspended``, the assignment cap for the range, the weekend-double
opt-in and who held the role on the previous duty day.

Things to know before editing:

- ``duty_roster.ortools_scheduler`` imports helpers from this module, some at
  module level, so this module imports it only inside ``generate_roster``.
  ``_saturday_anchor`` duplicates ``ortools_scheduler._weekend_key`` for the
  same reason.
- Operational season bounds are cached per year in a module-level dict for the
  life of the process. ``clear_operational_season_cache`` empties it and also
  deletes the cached default assignment cap from the Django cache.
- ``diagnose_empty_slot`` explains an unfilled slot with its own version of
  the eligibility checks, so a change to the legacy eligibility rules usually
  needs a matching change there.
"""

import calendar
import logging
import random
import time
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal

from django.core.cache import cache
from django.core.validators import MaxValueValidator, MinValueValidator

from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    DutyRoleDefinition,
    MemberBlackout,
)
from duty_roster.operational_calendar import get_operational_weekend
from duty_roster.utils.role_resolution import RoleResolutionService
from duty_roster.utils.roles import member_has_role
from members.constants.membership import DEFAULT_ROLES, ROLE_FIELD_MAP
from members.models import Member
from siteconfig.models import SiteConfiguration

logger = logging.getLogger("duty_roster.generator")

DUTY_ROLE_TO_ASSIGNMENT_FIELD = {
    role: f"{field_name}_id" for role, field_name in ROLE_FIELD_MAP.items()
}

DEFAULT_MAX_ASSIGNMENTS = 8
DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY = "duty_default_max_assignments_per_month"
DEFAULT_MAX_ASSIGNMENTS_CACHE_TTL_SECONDS = 300

PERCENT_FIELDS = {
    "instructor": "instructor_percent",
    "duty_officer": "duty_officer_percent",
    "assistant_duty_officer": "ado_percent",
    "towpilot": "towpilot_percent",
    "commercial_pilot": "commercial_pilot_percent",
}


def _member_has_role(member: Member, role: str) -> bool:
    return member_has_role(member, role)


# Cache for operational season boundaries
_operational_season_cache = {}


def clear_operational_season_cache():
    """Clear the operational season cache. Useful for testing."""
    global _operational_season_cache
    _operational_season_cache.clear()
    cache.delete(DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY)


def get_default_max_assignments_per_month() -> int:
    """Return site-configured fallback assignment cap for members without preferences.

    The value is kept in the Django cache for
    ``DEFAULT_MAX_ASSIGNMENTS_CACHE_TTL_SECONDS``. ``SiteConfiguration`` save
    and delete clear the key, but the project configures no shared cache
    backend (Django's default is a per-process ``LocMemCache``), so another
    worker can return the old value until its own entry expires.
    """
    cached_value = cache.get(DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY)
    if cached_value is not None:
        return int(cached_value)

    try:
        config = SiteConfiguration.objects.first()
        configured_value = (
            config.duty_default_max_assignments_per_month
            if config
            else DEFAULT_MAX_ASSIGNMENTS
        )
    except Exception as e:
        logger.warning(
            "Error fetching default max assignments from SiteConfiguration: %s", e
        )
        configured_value = DEFAULT_MAX_ASSIGNMENTS

    cache.set(
        DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY,
        configured_value,
        timeout=DEFAULT_MAX_ASSIGNMENTS_CACHE_TTL_SECONDS,
    )
    return configured_value


def default_rate_for_new_preference() -> Decimal:
    """Return the rate to store on a ``DutyPreference`` created for a member.

    This is the tenant default the member was scheduled under while they had
    no row (``get_default_max_assignments_per_month``), limited to the range
    the preference field accepts, because the tenant setting has no upper
    bound and the field does. Creating the row therefore does not change the
    member's cap at that moment, and in particular a tenant default of 0 stays
    0. The exception is a tenant default above the field's maximum, which is
    stored as that maximum.

    The result is a saved per-member rate: it does not follow later changes to
    the tenant default. Used by the ``import_duty_constraints`` and
    ``backfill_duty_preferences`` commands; the preference page starts a
    member's own first save from the model field default.
    """
    rate = Decimal(get_default_max_assignments_per_month())
    field = DutyPreference._meta.get_field("max_assignments_per_month")
    for validator in field.validators:
        if isinstance(validator, MaxValueValidator):
            rate = min(rate, validator.limit_value)
        elif isinstance(validator, MinValueValidator):
            rate = max(rate, validator.limit_value)
    return rate


def get_operational_season_bounds(year: int):
    """
    Get operational season boundaries for a given year with caching.

    Returns:
        Tuple of (season_start, season_end) or (None, None) if no config
    """
    cache_key = year
    if cache_key in _operational_season_cache:
        return _operational_season_cache[cache_key]

    try:
        config = SiteConfiguration.objects.first()
        if not config:
            result = (None, None)
            _operational_season_cache[cache_key] = result
            return result

        # Determine start and end dates if configured
        season_start = None
        season_end = None
        if config.operations_start_period:
            start_sat, start_sun = get_operational_weekend(
                year, config.operations_start_period
            )
            season_start = min(start_sat, start_sun)
        if config.operations_end_period:
            end_sat, end_sun = get_operational_weekend(
                year, config.operations_end_period
            )
            season_end = max(end_sat, end_sun)

        result = (season_start, season_end)
        _operational_season_cache[cache_key] = result
        return result

    except Exception as e:
        logger.warning(f"Error calculating operational season bounds for {year}: {e}")
        result = (None, None)
        _operational_season_cache[cache_key] = result
        return result


def is_within_operational_season(check_date: date) -> bool:
    """
    Check if a given date falls within the club's operational season.

    Args:
        check_date: The date to check

    Returns:
        True if the date is within the operational season, False otherwise
    """
    try:
        season_start, season_end = get_operational_season_bounds(check_date.year)

        # If neither is set, all dates are operational
        if not season_start and not season_end:
            return True
        # If only start is set, restrict to dates on/after start
        elif season_start and not season_end:
            return check_date >= season_start
        # If only end is set, restrict to dates on/before end
        elif season_end and not season_start:
            return check_date <= season_end
        # If both are set, restrict to dates between start and end
        else:
            # This must be the case where both are set (only remaining possibility)
            assert season_start is not None and season_end is not None
            return season_start <= check_date <= season_end

    except Exception as e:
        logger.warning(f"Error checking operational season for {check_date}: {e}")
        # If there's any error parsing, default to allowing the date
        return True


def resolve_roster_date_range(
    year: int | None = None,
    month: int | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[date, date]:
    """Resolve scheduling range from either explicit dates or year/month."""
    from django.utils.timezone import now

    if start_date and end_date:
        if start_date > end_date:
            raise ValueError("start_date cannot be after end_date")
        return start_date, end_date
    if start_date or end_date:
        raise ValueError(
            "Both start_date and end_date must be provided together, "
            "or neither to use the year/month fallback."
        )

    today = now().date()
    year = year or today.year
    month = month or today.month
    _, month_last_day = calendar.monthrange(year, month)
    return date(year, month, 1), date(year, month, month_last_day)


def get_weekend_dates_in_range(start_date: date, end_date: date) -> list[date]:
    """Return all Saturday/Sunday dates in inclusive [start_date, end_date] range."""
    current = start_date
    weekend_dates = []
    while current <= end_date:
        if current.weekday() in (5, 6):
            weekend_dates.append(current)
        current += timedelta(days=1)
    return weekend_dates


def _saturday_anchor(day: date) -> date:
    """Return the Saturday anchoring a Saturday or Sunday duty day.

    Mirrors ``ortools_scheduler._weekend_key`` so both schedulers group
    weekend days identically. Duplicated here because ortools_scheduler
    imports this module and importing back would be circular.
    """
    return day - timedelta(days=(day.weekday() - 5) % 7)


def get_previous_scheduled_assignment(anchor_date: date):
    """Return most recent scheduled DutyAssignment before anchor_date."""
    return (
        DutyAssignment.objects.filter(
            date__lt=anchor_date,
            is_scheduled=True,
        )
        .order_by("-date")
        .first()
    )


def count_calendar_months_inclusive(start_date: date, end_date: date) -> int:
    """Count calendar months touched by an inclusive date range."""
    return (
        ((end_date.year - start_date.year) * 12)
        + (end_date.month - start_date.month)
        + 1
    )


def calculate_assignment_cap(
    monthly_limit: int | float | Decimal,
    month_span: int,
) -> int:
    """Translate a monthly rate into an integer assignment cap over month span.

    Fractional totals are rounded up so members with small non-zero rates can still
    receive assignments in shorter windows.
    """
    if month_span <= 0:
        return 0
    if monthly_limit is None:
        return 0

    raw_total = Decimal(str(monthly_limit)) * Decimal(month_span)
    if raw_total <= 0:
        return 0

    return int(raw_total.to_integral_value(rounding=ROUND_CEILING))


def calculate_role_scarcity(
    members,
    prefs,
    blackouts,
    weekend_dates,
    role,
    *,
    role_eligibility_fn=None,
    eligible_percent_fields_fn=None,
    role_percent_value_fn=None,
):
    """
    Calculate scarcity score for a role based on actual availability.

    Lower score = more constrained = higher priority to assign first.

    Args:
        members: List of active Member objects
        prefs: Dict of member_id -> DutyPreference
        blackouts: Set of (member_id, date) tuples
        weekend_dates: List of date objects for the month
        role: Role name (e.g., 'towpilot', 'instructor')

    Returns:
        Dict with:
            - 'total_members': Total members with this role flag
            - 'avg_available_per_day': Average members available per day
            - 'scarcity_score': avg_available_per_day (lower = more critical)
            - 'availability_by_day': List of counts for each day
    """
    if not weekend_dates:
        return {
            "total_members": 0,
            "avg_available_per_day": 0,
            "scarcity_score": float("inf"),
            "availability_by_day": [],
        }

    role_eligibility_fn = role_eligibility_fn or _member_has_role

    resolved_eligible_percent_fields_fn = eligible_percent_fields_fn
    if resolved_eligible_percent_fields_fn is None:

        def default_eligible_percent_fields_fn(member):
            return [
                field
                for r, field in PERCENT_FIELDS.items()
                if _member_has_role(member, r)
            ]

        resolved_eligible_percent_fields_fn = default_eligible_percent_fields_fn

    resolved_role_percent_value_fn = role_percent_value_fn
    if resolved_role_percent_value_fn is None:

        def default_role_percent_value_fn(pref, role_name, all_zero):
            if all_zero:
                return 100
            return getattr(
                pref, PERCENT_FIELDS.get(role_name, f"{role_name}_percent"), 0
            )

        resolved_role_percent_value_fn = default_role_percent_value_fn

    # Count total members with this role
    total_with_role = sum(1 for m in members if role_eligibility_fn(m, role))

    # Count available members for each day
    availability_by_day = []
    for day in weekend_dates:
        available_count = 0
        for m in members:
            # Check if member has the role flag
            if not role_eligibility_fn(m, role):
                continue

            # Check DutyPreference constraints
            p = prefs.get(m.id)
            if p:
                # Member has preferences - check them
                if p.dont_schedule or p.scheduling_suspended:
                    continue
            # If no preference, treat as available (don't skip)

            # Check if blacked out on this day
            if (m.id, day) in blackouts:
                continue

            # Check role-specific percentage (skip if 0)
            # Only check percentages if member has DutyPreference
            if p:
                # Get all eligible role fields for this member
                eligible_role_fields = resolved_eligible_percent_fields_fn(m)

                # Determine if percentage is blocking
                if len(eligible_role_fields) == 1:
                    # Only eligible for one role - if percent is 0, treat as 100
                    field = eligible_role_fields[0]
                    pct = getattr(p, field, 0)
                    if pct == 0:
                        pct = 100
                else:
                    # Multiple roles - check if all are zero
                    all_zero = all(getattr(p, f, 0) == 0 for f in eligible_role_fields)
                    pct = resolved_role_percent_value_fn(p, role, all_zero)

                if pct == 0:
                    continue  # Skip if percentage explicitly set to 0

            # Count member as available (either has good percentage or no preference)
            available_count += 1

        availability_by_day.append(available_count)

    avg_available = (
        sum(availability_by_day) / len(availability_by_day)
        if availability_by_day
        else 0
    )

    # Scarcity score: average available members per day
    # Lower score = fewer available = more constrained = should assign first
    scarcity_score = avg_available if len(weekend_dates) > 0 else float("inf")

    logger.debug(
        f"Role '{role}' scarcity: {total_with_role} total members, "
        f"{avg_available:.1f} avg available/day, "
        f"score={scarcity_score:.2f}"
    )

    return {
        "total_members": total_with_role,
        "avg_available_per_day": avg_available,
        "scarcity_score": scarcity_score,
        "availability_by_day": availability_by_day,
    }


def diagnose_empty_slot(
    role,
    day,
    members,
    prefs,
    blackouts,
    avoidances,
    assignments,
    assigned_today,
    last_assigned=None,
    range_months=1,
):
    """
    Diagnose why a role slot couldn't be filled on a specific day.

    Args:
        last_assigned: Optional dict of role -> member_id for previous day's assignments

    Returns dict with:
        - total_members_with_role: Total members who have the role flag
        - reasons: Dict of reason -> list of member names
        - summary: Human-readable summary string
    """
    reasons = {
        "no_preference": [],  # Note: These are now ELIGIBLE, just informational
        "dont_schedule": [],
        "scheduling_suspended": [],
        "blacked_out": [],
        "avoids_someone": [],
        "already_assigned_today": [],
        "percent_zero": [],
        "max_assignments_reached": [],
        "no_role_flag": [],
        "assigned_yesterday": [],  # Anti-repeat constraint
    }

    total_with_role = 0
    default_cap = calculate_assignment_cap(
        get_default_max_assignments_per_month(), range_months
    )

    for m in members:
        # Check if member has the role flag
        has_role = _member_has_role(m, role)
        if not has_role:
            continue

        total_with_role += 1

        # Check preference exists
        p = prefs.get(m.id)
        if not p:
            # Note: Members without preferences are now treated as eligible!
            # This is just for informational purposes in diagnostics
            reasons["no_preference"].append(
                f"{m.full_display_name} (treated as eligible with defaults)"
            )
            # Continue checking other constraints with defaults
            if (m.id, day) in blackouts:
                reasons["blacked_out"].append(m.full_display_name)
                continue
            avoids_someone = False
            for o in assigned_today:
                if (m.id, o.id) in avoidances or (o.id, m.id) in avoidances:
                    reasons["avoids_someone"].append(
                        f"{m.full_display_name} (avoids {o.full_display_name})"
                    )
                    avoids_someone = True
                    break
            if avoids_someone:
                continue
            if m in assigned_today:
                reasons["already_assigned_today"].append(m.full_display_name)
                continue
            # Check anti-repeat constraint
            if last_assigned and last_assigned.get(role) == m.id:
                reasons["assigned_yesterday"].append(
                    f"{m.full_display_name} (did this role yesterday)"
                )
                continue
            if assignments[m.id] >= default_cap:
                reasons["max_assignments_reached"].append(
                    f"{m.full_display_name} ({assignments[m.id]}/{default_cap})"
                )
                continue
            # If we get here, member with no preference is actually eligible!
            continue

        # Member has preferences - check them
        # Check don't schedule flag
        if p.dont_schedule:
            reasons["dont_schedule"].append(m.full_display_name)
            continue

        # Check scheduling suspended
        if p.scheduling_suspended:
            reasons["scheduling_suspended"].append(m.full_display_name)
            continue

        # Check blackout
        if (m.id, day) in blackouts:
            reasons["blacked_out"].append(m.full_display_name)
            continue

        # Check avoidances
        avoids_someone = False
        for o in assigned_today:
            if (m.id, o.id) in avoidances or (o.id, m.id) in avoidances:
                reasons["avoids_someone"].append(
                    f"{m.full_display_name} (avoids {o.full_display_name})"
                )
                avoids_someone = True
                break
        if avoids_someone:
            continue

        # Check already assigned today
        if m in assigned_today:
            reasons["already_assigned_today"].append(m.full_display_name)
            continue

        # Check anti-repeat constraint
        if last_assigned and last_assigned.get(role) == m.id:
            reasons["assigned_yesterday"].append(
                f"{m.full_display_name} (did this role yesterday)"
            )
            continue

        # Check percentage
        eligible_role_fields = [
            field for r, field in PERCENT_FIELDS.items() if _member_has_role(m, r)
        ]

        if len(eligible_role_fields) == 1:
            field = eligible_role_fields[0]
            pct = getattr(p, field, 0)
            if pct == 0:
                pct = 100  # Single role, treat 0 as 100
        else:
            all_zero = all(getattr(p, f, 0) == 0 for f in eligible_role_fields)
            pct = (
                getattr(p, PERCENT_FIELDS.get(role, f"{role}_percent"), 0)
                if not all_zero
                else 100
            )

        if pct == 0:
            reasons["percent_zero"].append(m.full_display_name)
            continue

        # Check max assignments
        max_val = calculate_assignment_cap(
            getattr(p, "max_assignments_per_month", 0), range_months
        )
        if assignments[m.id] >= max_val:
            reasons["max_assignments_reached"].append(
                f"{m.full_display_name} ({assignments[m.id]}/{max_val})"
            )
            continue

    # Build human-readable summary
    # Note: "no_preference" is not included in summary because members without
    # preferences are treated as eligible (with default constraints). It's an
    # informational category, not a blocking reason.
    summary_parts = []
    if reasons["blacked_out"]:
        summary_parts.append(f"{len(reasons['blacked_out'])} blacked out")
    if reasons["already_assigned_today"]:
        summary_parts.append(
            f"{len(reasons['already_assigned_today'])} already assigned"
        )
    if reasons["assigned_yesterday"]:
        summary_parts.append(f"{len(reasons['assigned_yesterday'])} did role yesterday")
    if reasons["max_assignments_reached"]:
        summary_parts.append(
            f"{len(reasons['max_assignments_reached'])} at max assignments"
        )
    if reasons["scheduling_suspended"]:
        summary_parts.append(f"{len(reasons['scheduling_suspended'])} suspended")
    if reasons["dont_schedule"]:
        summary_parts.append(f"{len(reasons['dont_schedule'])} opted out")
    if reasons["percent_zero"]:
        summary_parts.append(f"{len(reasons['percent_zero'])} with 0% preference")
    if reasons["avoids_someone"]:
        summary_parts.append(f"{len(reasons['avoids_someone'])} avoiding co-workers")

    if not summary_parts:
        summary = f"No eligible members found for {role}"
    else:
        summary = f"No {role} available: " + ", ".join(summary_parts)

    return {
        "total_members_with_role": total_with_role,
        "reasons": reasons,
        "summary": summary,
    }


def _generate_roster_legacy(
    year=None,
    month=None,
    roles=None,
    exclude_dates=None,
    start_date=None,
    end_date=None,
):
    """
    Generate a duty roster for a given month using legacy weighted-random algorithm.

    DEPRECATED: This is the legacy greedy weighted-random scheduler. New code should
    use generate_roster() which routes to either this or OR-Tools based on feature flag.

    Args:
        year: Year to generate roster for (default: current year)
        month: Month to generate roster for (default: current month)
        roles: List of roles to schedule (default: DEFAULT_ROLES from constants)
        exclude_dates: Optional set/list of datetime.date objects to skip
            (e.g. dates the user has already removed from the proposed roster).
        start_date: Optional explicit scheduling range start (inclusive)
        end_date: Optional explicit scheduling range end (inclusive)

    Returns:
        List of dicts, each with:
            - 'date': a datetime.date for the duty day
            - 'slots': mapping of role name to assigned Member.id (or None if unfilled)
            - 'diagnostics': per-date scheduling diagnostics/metadata
    """
    start_date, end_date = resolve_roster_date_range(
        year=year,
        month=month,
        start_date=start_date,
        end_date=end_date,
    )
    month_span = count_calendar_months_inclusive(start_date, end_date)

    # Use provided roles or fall back to DEFAULT_ROLES
    roles_to_schedule = roles if roles is not None else DEFAULT_ROLES

    site_config = SiteConfiguration.objects.first()
    role_service = RoleResolutionService(site_configuration=site_config)
    role_percent_basis = {role: role for role in roles_to_schedule}
    role_eligible_member_ids = {}
    active_members_qs = Member.objects.filter(is_active=True)

    if site_config and site_config.enable_dynamic_duty_roles:
        role_defs_by_key = {
            role_def.key: role_def
            for role_def in DutyRoleDefinition.objects.filter(
                site_configuration=site_config,
                is_active=True,
                key__in=roles_to_schedule,
            )
        }
        for role in roles_to_schedule:
            role_def = role_defs_by_key.get(role)
            role_percent_basis[role] = (
                role_def.legacy_role_key
                if role_def and role_def.legacy_role_key
                else role
            )
            role_eligible_member_ids[role] = role_service.get_eligible_member_ids(
                role,
                members_queryset=active_members_qs,
            )

    def _member_has_scheduled_role(member, role):
        eligible_ids = role_eligible_member_ids.get(role)
        if eligible_ids is not None:
            return member.id in eligible_ids
        return _member_has_role(member, role)

    def _role_percent_field(role):
        basis_role = role_percent_basis.get(role, role)
        mapped_field = PERCENT_FIELDS.get(basis_role)
        if mapped_field:
            return mapped_field
        field_name = f"{basis_role}_percent"
        return field_name if hasattr(DutyPreference, field_name) else None

    def _role_percent_value(pref, role, all_zero):
        if all_zero:
            return 100
        field_name = _role_percent_field(role)
        if not field_name:
            return 100
        return getattr(pref, field_name, 0)

    def _eligible_percent_fields(member):
        fields = []
        for legacy_role, field_name in PERCENT_FIELDS.items():
            if _member_has_role(member, legacy_role):
                fields.append(field_name)
        # Keep deterministic order for diagnostics/behavior.
        return sorted(set(fields))

    all_weekend_dates = get_weekend_dates_in_range(start_date, end_date)

    # Filter weekend dates to only include those within operational season
    weekend_dates = [d for d in all_weekend_dates if is_within_operational_season(d)]

    # Log what dates were filtered out for debugging
    filtered_out = [d for d in all_weekend_dates if d not in weekend_dates]
    if filtered_out:
        logger.info(
            f"Filtered out {len(filtered_out)} weekend dates outside operational season: {filtered_out}"
        )

    # Exclude dates the user has already removed from the proposed roster
    if exclude_dates:
        exclude_set = set(exclude_dates)
        before_count = len(weekend_dates)
        weekend_dates = [d for d in weekend_dates if d not in exclude_set]
        excluded_count = before_count - len(weekend_dates)
        if excluded_count:
            logger.info(
                f"Excluded {excluded_count} user-removed dates from roster generation: "
                f"{sorted(exclude_set)}"
            )
    members = list(active_members_qs)
    prefs = {
        p.member_id: p for p in DutyPreference.objects.select_related("member").all()
    }
    avoidances = {(a.member_id, a.avoid_with_id) for a in DutyAvoidance.objects.all()}
    pairings = defaultdict(set)
    for p in DutyPairing.objects.all():
        pairings[p.member_id].add(p.pair_with_id)
    blackouts = {
        (b.member_id, b.date)
        for b in MemberBlackout.objects.filter(date__gte=start_date, date__lte=end_date)
    }
    assignments = defaultdict(int)
    # Mirrors the OR-Tools weekend-double constraint: a member without an
    # allow_weekend_double opt-in gets at most one assignment per weekend.
    # The legacy scheduler used to ignore this and silently book opted-out
    # members onto both Saturday and Sunday.
    # Each member maps to the set of weekend anchors they are committed to,
    # so an opening and a closing boundary seed never overwrite each other.
    member_weekend_anchor: dict[int, set[date]] = {}
    if weekend_dates:
        # Seed the tracker from assignments persisted at both range
        # boundaries. The opening seed stops a member who served on the
        # Saturday before this range starts from being re-booked on the
        # Sunday inside it; the closing seed stops the mirror case where a
        # day published after the range shares its weekend anchor with the
        # range's last duty days. Assignments inside the requested range are
        # excluded because publishing replaces them, so regenerating an
        # existing roster does not reject its own members. Read both the
        # legacy assignment fields and the normalized role rows, mirroring
        # ortools_scheduler's prior_weekends seeding.
        def seed_weekend_anchor(anchor: date) -> None:
            boundary_rows = list(
                DutyAssignment.objects.filter(
                    date__gte=anchor,
                    date__lte=anchor + timedelta(days=1),
                    is_scheduled=True,
                ).exclude(date__gte=start_date, date__lte=end_date)
            )
            # Resolve the effective members per (assignment, role), preferring
            # the normalized row exactly like DutyAssignment.get_member_for_role()
            # and ortools_scheduler's boundary seeding: a row's member wins over
            # a stale legacy field, a null row shadows only its matching legacy
            # field, a row for a role without a legacy field still contributes,
            # and a row mirrored onto its legacy field counts once.
            rows_by_assignment: dict[int, dict[str, int | None]] = defaultdict(dict)
            for assignment_id, role_key, member_id in DutyAssignmentRole.objects.filter(
                assignment__in=boundary_rows
            ).values_list("assignment_id", "role_key", "member_id"):
                rows_by_assignment[assignment_id][role_key] = member_id
            for assignment in boundary_rows:
                role_rows = rows_by_assignment.get(assignment.id, {})
                member_ids = {
                    member_id for member_id in role_rows.values() if member_id
                }
                shadowed_fields = {
                    f"{field_name}_id"
                    for role_key, field_name in DutyAssignment.LEGACY_ROLE_TO_FIELD.items()
                    if role_key in role_rows
                }
                member_ids.update(
                    member_id
                    for field_name in DutyAssignment.LEGACY_ROLE_TO_FIELD.values()
                    if f"{field_name}_id" not in shadowed_fields
                    and (member_id := getattr(assignment, f"{field_name}_id"))
                )
                for member_id in member_ids:
                    member_weekend_anchor.setdefault(member_id, set()).add(anchor)

        opening_anchor = _saturday_anchor(weekend_dates[0])
        seed_weekend_anchor(opening_anchor)
        closing_anchor = _saturday_anchor(weekend_dates[-1])
        if closing_anchor != opening_anchor:
            seed_weekend_anchor(closing_anchor)
    # Members with no DutyPreference row get the tenant's configured default
    # rate, the same source the OR-Tools scheduler and the diagnostics use.
    default_no_preference_cap = calculate_assignment_cap(
        get_default_max_assignments_per_month(), month_span
    )

    def last_key(m):
        p = prefs.get(m.id)
        d = getattr(p, "last_duty_date", None)
        return d or date(1900, 1, 1)

    def eligible(role, m, day, assigned):
        p = prefs.get(m.id)
        # Weekend-double opt-out: a member already assigned this weekend is
        # ineligible for further days of the same weekend unless they opted
        # in via DutyPreference.allow_weekend_double (no preference means no
        # opt-in, matching ortools_scheduler._member_allows_weekend_double).
        if _saturday_anchor(day) in member_weekend_anchor.get(m.id, ()) and not (
            p and p.allow_weekend_double
        ):
            logger.debug(
                f"{m.full_display_name}: Already assigned this weekend and "
                "has not opted in to weekend doubles."
            )
            return False
        if not p:
            # Member has no preference set - treat as eligible with defaults
            logger.debug(
                f"{m.full_display_name}: No DutyPreference found, using defaults (schedulable, 100% available)."
            )
            # Still check basic constraints even without preference
            if (m.id, day) in blackouts:
                logger.debug(f"{m.full_display_name}: Blacked out on {day}.")
                return False
            for o in assigned:
                if (m.id, o.id) in avoidances or (o.id, m.id) in avoidances:
                    logger.debug(
                        f"{m.full_display_name}: Avoids {o.full_display_name}."
                    )
                    return False
            if m in assigned:
                logger.debug(f"{m.full_display_name}: Already assigned today.")
                return False
            flag = _member_has_scheduled_role(m, role)
            if not flag:
                logger.debug(
                    f"{m.full_display_name}: Not eligible for role {role} (flag is False)."
                )
                return False
            if assignments[m.id] >= default_no_preference_cap:
                logger.debug(
                    f"{m.full_display_name}: Max assignments reached (using default {default_no_preference_cap})."
                )
                return False
            logger.debug(
                f"{m.full_display_name}: Eligible for {role} on {day} (no pref, treating as 100%)."
            )
            return True

        # Member has preferences - check them
        if p.dont_schedule:
            logger.debug(f"{m.full_display_name}: 'Don't schedule' is set.")
            return False
        if p.scheduling_suspended:
            logger.debug(f"{m.full_display_name}: Scheduling suspended.")
            return False
        if (m.id, day) in blackouts:
            logger.debug(f"{m.full_display_name}: Blacked out on {day}.")
            return False
        for o in assigned:
            if (m.id, o.id) in avoidances or (o.id, m.id) in avoidances:
                logger.debug(f"{m.full_display_name}: Avoids {o.full_display_name}.")
                return False
        if m in assigned:
            logger.debug(f"{m.full_display_name}: Already assigned today.")
            return False
        flag = _member_has_scheduled_role(m, role)
        eligible_role_fields = _eligible_percent_fields(m)
        if len(eligible_role_fields) == 1:
            field = eligible_role_fields[0]
            pct = getattr(p, field, 0)
            if pct == 0:
                logger.debug(
                    f"{m.full_display_name}: Only eligible for {role}, percent is 0, treating as 100%."
                )
                pct = 100
        else:
            all_zero = all(getattr(p, f, 0) == 0 for f in eligible_role_fields)
            pct = _role_percent_value(p, role, all_zero)
            if all_zero:
                logger.debug(
                    f"{m.full_display_name}: All eligible role percents are zero, treating {role} as 100%."
                )
        if not flag:
            logger.debug(
                f"{m.full_display_name}: Not eligible for role {role} (flag is False)."
            )
            return False
        if pct == 0:
            logger.debug(f"{m.full_display_name}: {role} percent is 0.")
            return False
        member_cap = calculate_assignment_cap(
            getattr(p, "max_assignments_per_month", 0), month_span
        )
        if assignments[m.id] >= member_cap:
            logger.debug(f"{m.full_display_name}: Max assignments per month reached.")
            return False
        logger.debug(
            f"{m.full_display_name}: Eligible for {role} on {day} (pct={pct})."
        )
        return True

    def choose(cands, role, assigned):
        weights = []
        for m in cands:
            p = prefs.get(m.id)
            eligible_role_fields = _eligible_percent_fields(m)
            if not p:
                # Member has no preference - treat as 100% available
                base = 100
            elif len(eligible_role_fields) == 1:
                field = eligible_role_fields[0]
                base = getattr(p, field, 0)
                if base == 0:
                    base = 100
            else:
                all_zero = all(getattr(p, f, 0) == 0 for f in eligible_role_fields)
                base = _role_percent_value(p, role, all_zero)
            w = base
            for o in assigned:
                if o.id in pairings.get(m.id, set()) or m.id in pairings.get(
                    o.id, set()
                ):
                    w *= 3
                    break
            logger.debug(
                f"Candidate: {m.full_display_name}, base weight: {base}, final weight: {w}"
            )
            weights.append(w)
        if not weights or sum(weights) == 0:
            logger.debug(f"No candidates with nonzero weights for role {role}.")
            return None
        chosen = random.choices(cands, weights=weights, k=1)[0]
        logger.debug(
            f"Chose {chosen.full_display_name} for role {role} from {[m.full_display_name for m in cands]}"
        )
        return chosen

    # Calculate role scarcity and prioritize most constrained roles first.
    role_scarcity = {
        role: calculate_role_scarcity(
            members,
            prefs,
            blackouts,
            weekend_dates,
            role,
            role_eligibility_fn=_member_has_scheduled_role,
            eligible_percent_fields_fn=_eligible_percent_fields,
            role_percent_value_fn=_role_percent_value,
        )
        for role in roles_to_schedule
    }

    # Sort roles by scarcity score (lowest = most constrained = highest priority)
    prioritized_roles = sorted(
        roles_to_schedule, key=lambda r: role_scarcity[r]["scarcity_score"]
    )

    logger.debug(
        f"Role assignment priority order (most constrained first): {prioritized_roles}"
    )
    for role in prioritized_roles:
        data = role_scarcity[role]
        logger.debug(
            f"  {role}: {data['total_members']} members, "
            f"{data['avg_available_per_day']:.1f} avg available/day, "
            f"score={data['scarcity_score']:.2f}"
        )

    schedule = []
    last_assigned = {role: None for role in roles_to_schedule}
    if weekend_dates:
        previous_assignment = get_previous_scheduled_assignment(weekend_dates[0])
        if previous_assignment:
            for role in roles_to_schedule:
                field_name = DUTY_ROLE_TO_ASSIGNMENT_FIELD.get(role)
                if field_name:
                    last_assigned[role] = getattr(previous_assignment, field_name)
    for day in weekend_dates:
        assigned_today = set()
        slots = {}
        diagnostics = {}
        for role in prioritized_roles:
            cands = [
                m
                for m in members
                if eligible(role, m, day, assigned_today)
                and m.id != last_assigned.get(role)
            ]
            cands.sort(key=last_key)
            sel = choose(cands, role, assigned_today)
            if sel:
                assigned_today.add(sel)
                assignments[sel.id] += 1
                member_weekend_anchor.setdefault(sel.id, set()).add(
                    _saturday_anchor(day)
                )
                slots[role] = sel.id
                diagnostics[role] = None  # No diagnostic needed for filled slots
            else:
                slots[role] = None
                # Generate diagnostic for empty slot
                diagnostics[role] = diagnose_empty_slot(
                    role,
                    day,
                    members,
                    prefs,
                    blackouts,
                    avoidances,
                    assignments,
                    assigned_today,
                    last_assigned,
                    range_months=month_span,
                )
        schedule.append({"date": day, "slots": slots, "diagnostics": diagnostics})
        last_assigned = slots.copy()
    return schedule


def generate_roster(
    year=None,
    month=None,
    roles=None,
    exclude_dates=None,
    start_date=None,
    end_date=None,
):
    """
    Generate duty roster using configured scheduler (OR-Tools or legacy).

    This is the main entry point for duty roster generation. It checks the
    SiteConfiguration feature flag to determine which scheduler to use:
    - If use_ortools_scheduler=True: Use OR-Tools constraint programming solver
    - If use_ortools_scheduler=False: Use legacy weighted-random algorithm

    If OR-Tools scheduler is enabled but fails, automatically falls back to legacy
    algorithm and logs the error for investigation.

    Args:
        year: Year to generate roster for (default: current year)
        month: Month to generate roster for (default: current month)
        roles: List of roles to schedule (default: DEFAULT_ROLES from constants)
        exclude_dates: Optional set/list of datetime.date objects to skip
            (e.g. dates the user has already removed from the proposed roster).
        start_date: Optional explicit scheduling range start (inclusive)
        end_date: Optional explicit scheduling range end (inclusive)

    Returns:
        List of dicts, each with:
            - 'date': a datetime.date for the duty day
            - 'slots': mapping of role name to assigned Member ID (or None if unfilled)
            - 'diagnostics': per-date scheduling diagnostics/metadata
    """
    # Normalize parameters to avoid None values in telemetry/logging
    start_date, end_date = resolve_roster_date_range(
        year=year,
        month=month,
        start_date=start_date,
        end_date=end_date,
    )
    year = start_date.year
    month = start_date.month
    roles = roles if roles is not None else DEFAULT_ROLES
    exclude_dates = exclude_dates or set()

    # Check feature flag
    try:
        config = SiteConfiguration.objects.first()
        use_ortools = config.use_ortools_scheduler if config else False
    except Exception as e:
        logger.warning(
            f"Failed to read SiteConfiguration, defaulting to legacy scheduler: {e}",
            exc_info=True,
        )
        use_ortools = False

    if use_ortools:
        try:
            logger.info(
                "Using OR-Tools constraint programming scheduler",
                extra={"year": year, "month": month, "roles": roles},
            )
            start_time = time.perf_counter()

            from duty_roster.ortools_scheduler import generate_roster_ortools

            schedule = generate_roster_ortools(
                year,
                month,
                roles,
                exclude_dates,
                start_date=start_date,
                end_date=end_date,
            )

            elapsed_ms = (time.perf_counter() - start_time) * 1000
            logger.info(
                f"OR-Tools scheduler completed successfully",
                extra={
                    "solve_time_ms": round(elapsed_ms, 2),
                    "year": year,
                    "month": month,
                    "num_days": len(schedule),
                    "scheduler": "ortools",
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                },
            )
            return schedule

        except RuntimeError as e:
            # Expected fallback path for infeasible models: keep logs concise and
            # avoid traceback spam in dev console.
            logger.warning(
                "OR-Tools scheduler returned no feasible solution; falling back to "
                f"legacy algorithm: {e}",
                extra={"year": year, "month": month, "error": str(e)},
            )
            # Fall through to legacy scheduler
        except Exception as e:
            logger.error(
                f"OR-Tools scheduler crashed unexpectedly; falling back to legacy algorithm: {e}",
                extra={"year": year, "month": month, "error": str(e)},
                exc_info=True,
            )
            # Fall through to legacy scheduler

    # Use legacy scheduler
    logger.info(
        "Using legacy weighted-random scheduler",
        extra={"year": year, "month": month, "roles": roles, "scheduler": "legacy"},
    )
    start_time = time.perf_counter()

    schedule = _generate_roster_legacy(
        year,
        month,
        roles,
        exclude_dates,
        start_date=start_date,
        end_date=end_date,
    )

    elapsed_ms = (time.perf_counter() - start_time) * 1000
    logger.info(
        f"Legacy scheduler completed successfully",
        extra={
            "solve_time_ms": round(elapsed_ms, 2),
            "year": year,
            "month": month,
            "num_days": len(schedule),
            "scheduler": "legacy",
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
        },
    )
    return schedule


def generate_roster_legacy(
    year=None,
    month=None,
    roles=None,
    exclude_dates=None,
    start_date=None,
    end_date=None,
):
    """
    Generate duty roster using legacy weighted-random algorithm.

    This is a public wrapper for the legacy scheduler, intended for:
    - Comparison scripts that need to explicitly test legacy algorithm
    - Diagnostic/debugging tools
    - Migration/testing scenarios

    For normal roster generation, use generate_roster() which respects the
    feature flag and provides automatic fallback.

    Args:
        year: Year to generate roster for (default: current year)
        month: Month to generate roster for (default: current month)
        roles: List of roles to schedule (default: DEFAULT_ROLES from constants)
        exclude_dates: Optional set/list of datetime.date objects to skip

    Returns:
        List of dicts, each with 'date', 'slots', and 'diagnostics'
    """
    return _generate_roster_legacy(
        year,
        month,
        roles,
        exclude_dates,
        start_date=start_date,
        end_date=end_date,
    )
