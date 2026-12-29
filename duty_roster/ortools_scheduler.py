"""
Production OR-Tools scheduler for duty roster generation.

This module implements a constraint programming approach to duty roster scheduling
using Google OR-Tools CP-SAT solver. It replaces the greedy weighted-random algorithm
with a declarative constraint model that searches for optimal solutions and, when proven
within configured limits, returns an optimal schedule; otherwise it returns the best
feasible schedule found (or infeasibility/unknown).

Phase 2 Implementation: Full production constraints matching legacy scheduler behavior.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from django.db.models import Q
from ortools.sat.python import cp_model

from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyAvoidance,
    DutyPairing,
    DutyPreference,
    DutyRoleDefinition,
    MemberBlackout,
)
from duty_roster.roster_generator import (
    calculate_assignment_cap,
    get_default_max_assignments_per_month,
)
from duty_roster.utils.role_resolution import RoleResolutionService
from duty_roster.utils.roles import member_has_role
from members.models import Member
from siteconfig.models import SiteConfiguration

logger = logging.getLogger("duty_roster.ortools_scheduler")


def _member_has_role(member: Member, role: str) -> bool:
    return member_has_role(member, role)


def _weekend_key(day: date) -> date:
    """Return the Saturday anchoring a Saturday or Sunday duty day."""
    return day - timedelta(days=(day.weekday() - 5) % 7)


# Constants
PAIRING_BONUS_WEIGHT = (
    40  # Modest per-day bonus for co-scheduling a preferred pair. Kept well below
    # FAIRNESS_PENALTY_WEIGHT so a fair number of duty days dominates; the bonus
    # mostly aligns the rarer partner's duties with the more frequent partner,
    # who may still have unpaired extras.
)
FAIRNESS_PENALTY_WEIGHT = (
    200  # Weight for the first (most valuable) fair assignment step
)
FAIRNESS_STEP_DECREMENT = (
    40  # Each additional assignment up to target is worth this much less
)
FAIRNESS_MIN_STEP_WEIGHT = (
    20  # Floor so later steps still nudge the solver toward the target
)
MAX_ASSIGNMENT_CONCENTRATION_WEIGHT = (
    120  # Extra penalty for high single-member assignment concentration
)
ROLE_SPLIT_BALANCE_WEIGHT = (
    1  # Penalty weight for drifting away from preferred multi-role split
)
WEEKEND_SPACING_PENALTY_BY_LAG_WEEKS = {
    1: 60,
    2: 20,
    3: 5,
}
WEEKEND_SPACING_CONSISTENCY_WEIGHT = 4
# Spacing is modeled per member-weekend (not per member-day), which is far
# cheaper and lets it stay enabled on full two-month chunks. The guard remains
# as a last-resort safety valve for unusually huge problems.
MAX_WEEKEND_SPACING_PAIR_TERMS = 25000
# Bonus for assigning a member on their preferred day of the weekend (sat/sun).
PREFERRED_DAY_BONUS_WEIGHT = 20

ROLE_PERCENT_FIELD_MAP = {
    "instructor": "instructor_percent",
    "towpilot": "towpilot_percent",
    "duty_officer": "duty_officer_percent",
    "assistant_duty_officer": "ado_percent",
    "commercial_pilot": "commercial_pilot_percent",
}


@dataclass
class SchedulingData:
    """
    Container for all data needed by the OR-Tools scheduler.

    Extracted from Django ORM and preprocessed for efficient constraint creation.
    """

    members: list[Member]
    duty_days: list[date]
    roles: list[str]
    preferences: dict[int, DutyPreference]
    blackouts: set[tuple[int, date]]
    avoidances: set[tuple[int, int]]
    pairings: set[tuple[int, int]]
    role_scarcity: dict[str, dict[str, Any]]
    earliest_duty_day: date
    role_eligible_member_ids: dict[str, set[int]] = field(default_factory=dict)
    role_percent_basis: dict[str, str] = field(default_factory=dict)
    month_span: int = 1
    prior_assignments: dict[str, int | None] = field(default_factory=dict)
    # Assignment counts already scheduled earlier in the season, keyed by member
    # id. Used to balance cumulative load when the season is generated in chunks.
    prior_assignment_counts: dict[int, int] = field(default_factory=dict)
    prior_role_counts: dict[tuple[int, str], int] = field(default_factory=dict)
    # Already-scheduled weekend anchors outside this scheduling range: the
    # weekend preceding the range and, when a day was published just after the
    # range, the trailing weekend the range shares with it. Both are treated as
    # committed history by the weekend-double constraint and the spacing
    # objective. Keyed by (member_id, Saturday anchor of the weekend).
    prior_weekends: set[tuple[int, date]] = field(default_factory=set)


class DutyRosterScheduler:
    """
    OR-Tools constraint programming scheduler for duty roster generation.

    This class encapsulates the constraint model, solver configuration, and
    result extraction logic for optimal duty roster scheduling.

    Usage:
        data = extract_scheduling_data(year=2026, month=3, roles=DEFAULT_ROLES)
        scheduler = DutyRosterScheduler(data)
        schedule = scheduler.solve()
    """

    def __init__(
        self,
        data: SchedulingData,
        *,
        enforce_anti_repeat: bool = True,
        enforce_adjacent_weekend_spacing: bool = True,
    ):
        """
        Initialize scheduler with preprocessed data.

        Args:
            data: SchedulingData object with all necessary scheduling information
        """
        self.data = data
        self.enforce_anti_repeat = enforce_anti_repeat
        self.enforce_adjacent_weekend_spacing = enforce_adjacent_weekend_spacing
        self.model = cp_model.CpModel()
        self.x = {}  # Decision variables: x[member_id, role, day] = BoolVar
        self.solver = cp_model.CpSolver()
        self._adjacent_spacing_constraints_added = 0

        # Configure solver parameters
        self.solver.parameters.max_time_in_seconds = 30.0
        self.solver.parameters.num_search_workers = 8
        self.solver.parameters.log_search_progress = False  # Set to True for debugging

    def _create_decision_variables(self):
        """
        Create decision variables x[member_id, role, day] for valid assignments.

        Uses sparse variable creation: only creates variables for (member, role, day)
        tuples that are potentially valid (i.e., not blocked by hard constraints).

        This reduces the variable count by ~60-80% compared to naive full creation.

        A member whose assignment cap for the range is 0 gets no variables at
        all, exactly like a ``dont_schedule`` or suspended member.
        """
        logger.info("Creating decision variables (sparse creation)...")
        valid_tuples = set()
        default_monthly_limit = get_default_max_assignments_per_month()

        for member in self.data.members:
            pref = self.data.preferences.get(member.id)

            # Skip globally blocked members
            if pref and (pref.dont_schedule or pref.scheduling_suspended):
                logger.debug(
                    f"Skipping {member.full_display_name}: dont_schedule or suspended"
                )
                continue

            # A cap of 0 means "never schedule". Leaving the member without
            # variables (rather than adding a "<= 0" constraint) also keeps them
            # out of the fairness targets, which count every member that has a
            # variable, and lets a slot only they could fill fail fast in
            # _add_one_assignment_per_slot instead of as a bare INFEASIBLE.
            if self._assignment_cap(pref, default_monthly_limit) == 0:
                logger.debug(
                    f"Skipping {member.full_display_name}: assignment cap is 0"
                )
                continue

            for role in self.data.roles:
                # Check role qualification
                if not self._is_member_eligible_for_role(member, role):
                    continue  # Member not qualified for this role

                # Check role percentage (hard constraint if 0% and not overridden)
                if not self._is_role_allowed(member, role, pref):
                    logger.debug(
                        f"Skipping {member.full_display_name} for {role}: 0% preference"
                    )
                    continue

                for day in self.data.duty_days:
                    # Check blackout
                    if (member.id, day) in self.data.blackouts:
                        continue  # Member blacked out on this day

                    # Tuple is valid - create variable
                    valid_tuples.add((member.id, role, day))

        # Create BoolVars for all valid tuples in a deterministic order
        for member_id, role, day in sorted(
            valid_tuples, key=lambda t: (t[0], t[1], t[2])
        ):
            var_name = f"x_{member_id}_{role}_{day}"
            self.x[member_id, role, day] = self.model.NewBoolVar(var_name)

        logger.info(
            f"Created {len(self.x)} decision variables from {len(valid_tuples)} valid tuples"
        )

    def _assignment_cap(
        self, pref: DutyPreference | None, default_monthly_limit: int
    ) -> int:
        """Return the most assignments a member may receive in this range.

        The monthly rate comes from the member's ``DutyPreference``, or from
        ``default_monthly_limit`` when they have none, and is scaled to the
        range by ``calculate_assignment_cap``. A result of 0 means the member
        must not be scheduled at all.
        """
        monthly_limit = (
            pref.max_assignments_per_month if pref else default_monthly_limit
        )
        return calculate_assignment_cap(monthly_limit, self.data.month_span)

    def _is_role_allowed(
        self, member: Member, role: str, pref: DutyPreference | None
    ) -> bool:
        """
        Check if member can be assigned to role based on percentage preferences.

        Implements the complex 0% override logic:
        - If member has only one eligible role and percent is 0, treat as 100% (allowed)
        - If member has multiple roles and all are 0%, treat all as 100% (allowed)
        - Otherwise, 0% means not allowed (hard constraint)

        Args:
            member: Member object
            role: Role name (e.g., 'instructor')
            pref: DutyPreference object or None

        Returns:
            True if member can be assigned to role, False if blocked by 0% preference
        """
        if not pref:
            return True  # No preference = treat as 100% for all roles

        # Get percent for this role
        percent = self._get_role_percent(pref, role)

        # Determine member's full percent-basis capabilities, not just the
        # currently scheduled role subset.
        eligible_roles = self._get_member_eligible_percent_roles(member)

        if len(eligible_roles) == 1:
            # Single role: treat 0% as 100% (override logic)
            return True

        # Multiple roles: check if all are zero
        all_zero = all(self._get_role_percent(pref, r) == 0 for r in eligible_roles)
        if all_zero:
            # All zero: treat all as 100% (override logic)
            return True

        # Not all zero: enforce 0% as hard constraint (not allowed)
        return percent > 0

    def _get_role_percent(self, pref: DutyPreference, role: str) -> int:
        """
        Get preference percentage for a role.

        Args:
            pref: DutyPreference object
            role: Role name

        Returns:
            Preference percentage (0-100)
        """
        percent_basis_role = self.data.role_percent_basis.get(role, role)
        mapped_field = ROLE_PERCENT_FIELD_MAP.get(percent_basis_role)
        if mapped_field:
            return getattr(pref, mapped_field, 0)
        field_name = f"{percent_basis_role}_percent"
        if hasattr(pref, field_name):
            return getattr(pref, field_name, 0)
        return 100

    def _get_member_eligible_percent_roles(self, member: Member) -> list[str]:
        """Return full percent-basis roles applicable to this member.

        This intentionally considers all legacy percent-bearing capabilities,
        not only the current scheduled subset, so 0% override semantics remain
        consistent when scheduling a subset of roles.
        """
        eligible_roles = [
            role for role in ROLE_PERCENT_FIELD_MAP if _member_has_role(member, role)
        ]

        for scheduled_role in self.data.roles:
            if not self._is_member_eligible_for_role(member, scheduled_role):
                continue
            percent_basis_role = self.data.role_percent_basis.get(
                scheduled_role, scheduled_role
            )
            if (
                percent_basis_role in ROLE_PERCENT_FIELD_MAP
                and percent_basis_role not in eligible_roles
            ):
                eligible_roles.append(percent_basis_role)

        if not eligible_roles:
            return [
                role
                for role in self.data.roles
                if self._is_member_eligible_for_role(member, role)
            ]
        return eligible_roles

    def _is_member_eligible_for_role(self, member: Member, role: str) -> bool:
        """Check member eligibility for legacy and dynamic roles.

        For dynamic roles this uses precomputed eligible member IDs generated by
        RoleResolutionService. For legacy roles it falls back to direct member
        role flags via member_has_role.
        """
        eligible_ids = self.data.role_eligible_member_ids.get(role)
        if eligible_ids is not None:
            return member.id in eligible_ids
        return _member_has_role(member, role)

    def _add_hard_constraints(self):
        """
        Add all hard constraints to the model.

        Hard constraints MUST be satisfied for a valid solution:
        1. One assignment per slot (100% slot fill)
        2. Avoidance constraints (can't work with certain members)
        3. One assignment per day (no double-booking)
        4. Anti-repeat constraint (no same role on consecutive days)
        5. Adjacent-weekend same-role spacing
        6. Weekend doubles only for opted-in members
        7. Max assignments per month

        Additional eligibility constraints (role qualification, blackout,
        dont_schedule/suspended, a zero assignment cap, and role-percentage
        gating) are enforced during sparse decision-variable creation.
        """
        logger.info("Adding hard constraints...")

        # Constraint 1: One assignment per slot
        self._add_one_assignment_per_slot()

        # Constraint 2: Avoidance constraints
        self._add_avoidance_constraints()

        # Constraint 3: One assignment per day
        self._add_one_assignment_per_day()

        # Constraint 4: Anti-repeat constraint
        if self.enforce_anti_repeat:
            self._add_anti_repeat_constraints()

        # Constraint 5: Adjacent-weekend same-role spacing
        if self.enforce_adjacent_weekend_spacing:
            self._add_adjacent_weekend_spacing_constraints()

        # Constraint 5b: No Saturday+Sunday double unless the member opted in
        self._add_weekend_double_constraints()

        # Constraint 6: Max assignments per month
        self._add_max_assignments_constraints()

        # Constraint 7: Carry-over anti-repeat from prior duty day
        self._add_carryover_anti_repeat_constraints()

        logger.info("Hard constraints added successfully")

    def _add_one_assignment_per_slot(self):
        """
        Constraint: Each role on each day must have exactly one member assigned.

        Ensures 100% slot fill rate.
        """
        # Prioritize roles by scarcity (most constrained first)
        prioritized_roles = sorted(
            self.data.roles, key=lambda r: self.data.role_scarcity[r]["scarcity_score"]
        )

        logger.debug(f"Role priority order (by scarcity): {prioritized_roles}")

        for role in prioritized_roles:
            for day in self.data.duty_days:
                # Sum over all members: exactly one must be assigned
                members_for_slot = [
                    self.x[m.id, role, day]
                    for m in self.data.members
                    if (m.id, role, day) in self.x
                ]

                if members_for_slot:
                    self.model.Add(sum(members_for_slot) == 1)
                else:
                    # No eligible members for this slot - fail fast with clear diagnostics
                    message = f"No eligible members for {role} on {day} - schedule infeasible."
                    logger.error(message)
                    raise RuntimeError(message)

    def _add_avoidance_constraints(self):
        """
        Constraint: Members who avoid each other cannot be assigned on the same day.

        If (m1, m2) is in avoidances, then at most one of m1 or m2 can be assigned
        on any given day (across all roles).
        """
        for m1_id, m2_id in sorted(self.data.avoidances):
            for day in self.data.duty_days:
                # Collect all assignments for m1 on this day
                m1_assignments = [
                    self.x[m1_id, role, day]
                    for role in self.data.roles
                    if (m1_id, role, day) in self.x
                ]

                # Collect all assignments for m2 on this day
                m2_assignments = [
                    self.x[m2_id, role, day]
                    for role in self.data.roles
                    if (m2_id, role, day) in self.x
                ]

                # At most one of (m1 assigned, m2 assigned) can be true
                if m1_assignments and m2_assignments:
                    self.model.Add(sum(m1_assignments) + sum(m2_assignments) <= 1)

    def _add_one_assignment_per_day(self):
        """
        Constraint: Members can be assigned to at most one role per day.

        Prevents double-booking (e.g., member assigned as both instructor and towpilot).
        """
        for member in self.data.members:
            for day in self.data.duty_days:
                # Sum over all roles: at most one
                assignments_today = [
                    self.x[member.id, role, day]
                    for role in self.data.roles
                    if (member.id, role, day) in self.x
                ]

                if (
                    len(assignments_today) > 1
                ):  # Only constrain if multiple roles possible
                    self.model.Add(sum(assignments_today) <= 1)

    def _add_anti_repeat_constraints(self):
        """
        Constraint: Members cannot do the same role on consecutive duty days.

        Applies to adjacent entries in the duty day sequence, which preserves
        historical behavior for weekend rosters where the next duty day may be
        several calendar days later (for example Sunday -> next Saturday).
        """
        sorted_days = sorted(set(self.data.duty_days))
        role_candidates_by_day = {
            role: {
                day: [m.id for m in self.data.members if (m.id, role, day) in self.x]
                for day in sorted_days
            }
            for role in self.data.roles
        }

        for member in self.data.members:
            for role in self.data.roles:
                for i in range(len(sorted_days) - 1):
                    day1 = sorted_days[i]
                    day2 = sorted_days[i + 1]

                    # Feasibility guard: only enforce anti-repeat when both
                    # consecutive duty-day slots have at least two candidates.
                    if (
                        len(role_candidates_by_day[role].get(day1, [])) < 2
                        or len(role_candidates_by_day[role].get(day2, [])) < 2
                    ):
                        continue

                    # Check if both variables exist in our sparse set
                    key1 = (member.id, role, day1)
                    key2 = (member.id, role, day2)

                    if key1 in self.x and key2 in self.x:
                        # Constraint: can't do same role on consecutive duty days
                        self.model.Add(self.x[key1] + self.x[key2] <= 1)

    def _has_adjacent_weekday_pairs(self) -> bool:
        """Return True when any duty day has a matching day exactly 7 days later."""
        duty_day_set = set(self.data.duty_days)
        return any((day + timedelta(days=7)) in duty_day_set for day in duty_day_set)

    def _member_allows_weekend_double(self, member_id: int) -> bool:
        """Return effective weekend-double opt-in state for a member."""
        pref = self.data.preferences.get(member_id)
        return bool(pref and pref.allow_weekend_double)

    def _add_adjacent_weekend_spacing_constraints(self):
        """
        Constraint: selected members cannot repeat the same role on adjacent weekends.

        Assignment on weekend N blocks assignment to the same role/day-of-week
        on weekend N+1 when sufficient candidates are available.

        This is intentionally narrower than a full "any duty on adjacent weekends"
        block to reduce infeasibility in sparse rosters while still addressing
        repetitive same-role assignment patterns.
        """
        if len(self.data.duty_days) < 2:
            return

        if not self._has_adjacent_weekday_pairs():
            return

        duty_day_set = set(self.data.duty_days)
        sorted_days = sorted(duty_day_set)

        for role in self.data.roles:
            # Candidate pool per (role, day) from sparse decision variables.
            role_candidates_by_day = {
                day: [m.id for m in self.data.members if (m.id, role, day) in self.x]
                for day in sorted_days
            }

            for day1 in sorted_days:
                day2 = day1 + timedelta(days=7)

                # Enforce spacing whenever the same weekday exists on the adjacent weekend,
                # regardless of other duty days in between (e.g. Saturday/Sunday schedules).
                if day2 not in duty_day_set:
                    continue

                # Feasibility guard: only enforce this hard spacing constraint when
                # both adjacent same-weekday slots have at least two eligible candidates.
                # If either side has just one candidate, hard-blocking that member can make
                # the model infeasible, so we rely on soft spacing objective instead.
                if (
                    len(role_candidates_by_day.get(day1, [])) < 2
                    or len(role_candidates_by_day.get(day2, [])) < 2
                ):
                    continue

                for member in self.data.members:
                    key1 = (member.id, role, day1)
                    key2 = (member.id, role, day2)
                    if key1 in self.x and key2 in self.x:
                        self.model.Add(self.x[key1] + self.x[key2] <= 1)
                        self._adjacent_spacing_constraints_added += 1

    def _add_weekend_double_constraints(self):
        """Constraint: at most one assignment per weekend unless opted in.

        ``allow_weekend_double`` means a member is willing to work both Saturday
        and Sunday of the same weekend. Members who did not opt in are limited to
        a single assignment across that weekend, in any role.
        """
        weekend_days: dict[date, list[date]] = {}
        for day in self.data.duty_days:
            if day.weekday() in (5, 6):
                weekend_days.setdefault(_weekend_key(day), []).append(day)

        for member in self.data.members:
            if self._member_allows_weekend_double(member.id):
                continue
            for days in weekend_days.values():
                assignments = [
                    self.x[member.id, role, day]
                    for role in self.data.roles
                    for day in days
                    if (member.id, role, day) in self.x
                ]
                if (member.id, _weekend_key(days[0])) in self.data.prior_weekends:
                    self.model.Add(sum(assignments) == 0)
                elif len(days) >= 2 and len(assignments) > 1:
                    self.model.Add(sum(assignments) <= 1)

    def _add_max_assignments_constraints(self):
        """
        Constraint: Members cannot exceed their max assignments per month.

        Members without a DutyPreference use the site-configurable default
        max-assignments-per-month value (defaulting to 8 if not configured).

        A member whose cap is 0 has no decision variables (see
        _create_decision_variables), so there is nothing to constrain here.
        """
        default_monthly_limit = get_default_max_assignments_per_month()

        for member in self.data.members:
            pref = self.data.preferences.get(member.id)
            max_assignments = self._assignment_cap(pref, default_monthly_limit)

            # Sum all assignments for this member
            total_assignments = [
                self.x[member.id, role, day]
                for role in self.data.roles
                for day in self.data.duty_days
                if (member.id, role, day) in self.x
            ]

            if total_assignments:
                self.model.Add(sum(total_assignments) <= max_assignments)

    def _add_carryover_anti_repeat_constraints(self):
        """Block same-role repeats from prior duty day into first scheduled day."""
        if not self.data.duty_days:
            return

        first_day = self.data.duty_days[0]
        for role in self.data.roles:
            prior_member_id = self.data.prior_assignments.get(role)
            if not prior_member_id:
                continue

            key = (prior_member_id, role, first_day)
            alternative_candidates = [
                self.x[m.id, role, first_day]
                for m in self.data.members
                if m.id != prior_member_id and (m.id, role, first_day) in self.x
            ]

            # Only enforce carry-over hard-block when at least one alternative
            # candidate can satisfy the slot on the first generated day.
            if key in self.x and alternative_candidates:
                self.model.Add(self.x[key] == 0)

    def _compute_assignment_targets(self):
        """Compute how many slots each qualified member should pick up.

        Targets balance cumulative season load: prior assignments from earlier
        chunks are subtracted from a rounded fair cumulative share. The
        cumulative target also indexes the concave fairness reward so members who
        fell behind in earlier chunks are pulled back up.
        """
        self.total_slots = len(self.data.duty_days) * len(self.data.roles)
        self.qualified_members = [
            m
            for m in self.data.members
            if any(
                (m.id, role, day) in self.x
                for role in self.data.roles
                for day in self.data.duty_days
            )
        ]
        self.member_targets = {}
        self.target_cumulative = 0
        if not self.qualified_members or self.total_slots == 0:
            return

        prior_counts = self.data.prior_assignment_counts
        prior_total = sum(prior_counts.get(m.id, 0) for m in self.qualified_members)
        cumulative_slots = prior_total + self.total_slots
        avg_assignments = cumulative_slots / len(self.qualified_members)
        # Round half up to the nearest fair cumulative share. A floor target is
        # degenerate: with a fixed chunk total, piling extras onto a few members
        # costs the same as spreading them, so the fairness term stops flattening
        # the load. Never let the share collapse to 0 when slots are scarcer than
        # members, or the same degeneracy returns.
        target_cumulative = max(1, int(avg_assignments + 0.5))
        self.target_cumulative = target_cumulative
        logger.debug(
            f"Fairness targets: {len(self.qualified_members)} qualified members, "
            f"prior={prior_total}, cumulative avg={avg_assignments:.2f}, "
            f"target={target_cumulative}"
        )
        for member in self.qualified_members:
            prior_load = prior_counts.get(member.id, 0)
            self.member_targets[member.id] = max(0, target_cumulative - prior_load)

    def _add_objective_function(self):
        """
        Add objective function to maximize member satisfaction and fairness.

        Soft constraints (preferences) are encoded as weighted terms in the objective:
        1. Role preference weighting (higher % = higher weight)
        2. Pairing affinity bonus (members who prefer to work together)
        3. Last duty date balancing (prioritize members who haven't worked recently)
        4. Balanced assignment distribution (minimize variance across members)
        5. Multi-role split balancing (reduce drift from configured role split)
        6. Weekend spacing preference (favor wider, more consistent repeat gaps)

        The solver will maximize the sum of these weighted terms while respecting
        all hard constraints.
        """
        logger.info("Building objective function...")
        objective_terms = []

        self._compute_assignment_targets()

        # Soft constraint 1: Role preference weighting
        for member in self.data.members:
            for role in self.data.roles:
                for day in self.data.duty_days:
                    if (member.id, role, day) in self.x:
                        weight = self._calculate_preference_weight(member, role)
                        objective_terms.append(weight * self.x[member.id, role, day])

        # Soft constraint 2: Modest pairing affinity bonus. Fairness dominates the
        # duty-day counts; this only nudges same-day co-assignment for preferred
        # pairs, so the rarer partner's duties tend to coincide with the more
        # frequent partner while the frequent partner can still have extras.
        # Indicators are only needed for paired members, which keeps the model
        # small; weekend spacing uses its own (cheaper) weekend indicators.
        paired_member_ids = {
            member_id for pairing in self.data.pairings for member_id in pairing
        }
        member_assigned_on_day = {}
        for day in self.data.duty_days:
            for member in self.data.members:
                if member.id not in paired_member_ids:
                    continue
                member_vars = [
                    self.x[member.id, role, day]
                    for role in self.data.roles
                    if (member.id, role, day) in self.x
                ]
                if member_vars:
                    assigned_var = self.model.NewBoolVar(f"assigned_{member.id}_{day}")
                    self.model.AddMaxEquality(assigned_var, member_vars)
                    member_assigned_on_day[member.id, day] = assigned_var

        # Apply pairing bonuses using cached indicators
        for day in self.data.duty_days:
            for m1_id, m2_id in sorted(self.data.pairings):
                # Check if both members have cached assignment indicators for this day
                if (m1_id, day) in member_assigned_on_day and (
                    m2_id,
                    day,
                ) in member_assigned_on_day:
                    m1_assigned = member_assigned_on_day[m1_id, day]
                    m2_assigned = member_assigned_on_day[m2_id, day]

                    # Create indicator: both_assigned = 1 iff both assigned
                    both_assigned = self.model.NewBoolVar(
                        f"paired_{m1_id}_{m2_id}_{day}"
                    )

                    # both_assigned = m1_assigned AND m2_assigned
                    self.model.AddBoolAnd([m1_assigned, m2_assigned]).OnlyEnforceIf(
                        both_assigned
                    )
                    self.model.AddBoolOr(
                        [m1_assigned.Not(), m2_assigned.Not()]
                    ).OnlyEnforceIf(both_assigned.Not())

                    objective_terms.append(PAIRING_BONUS_WEIGHT * both_assigned)

        # Soft constraint 2b: Preferred weekend day (Sat/Sun). Modest weight so it
        # breaks ties and nudges choices without overriding fairness or pairing.
        for member in self.data.members:
            pref = self.data.preferences.get(member.id)
            if not pref or pref.preferred_day not in ("sat", "sun"):
                continue
            wanted_weekday = 5 if pref.preferred_day == "sat" else 6
            for role in self.data.roles:
                for day in self.data.duty_days:
                    if day.weekday() != wanted_weekday:
                        continue
                    if (member.id, role, day) in self.x:
                        objective_terms.append(
                            PREFERRED_DAY_BONUS_WEIGHT * self.x[member.id, role, day]
                        )

        # Soft constraint 3: Last duty date balancing
        for member in self.data.members:
            pref = self.data.preferences.get(member.id)
            last_duty = (
                pref.last_duty_date
                if (pref and pref.last_duty_date)
                else date(1900, 1, 1)
            )
            days_since = (self.data.earliest_duty_day - last_duty).days

            # Cap staleness to prevent dominating objective (max 365 days = 1 year)
            # This prevents very large weights (45k+) for members who have never worked
            staleness_weight = min(max(0, days_since), 365)

            for role in self.data.roles:
                for day in self.data.duty_days:
                    if (member.id, role, day) in self.x:
                        objective_terms.append(
                            staleness_weight * self.x[member.id, role, day]
                        )

        # Soft constraint 4: Balanced assignment distribution (fairness within month)
        # Minimize variance in total assignments across qualified members
        total_slots = self.total_slots
        qualified_members = self.qualified_members

        if qualified_members:
            member_total_assignment_vars = []

            # For each qualified member, penalize deviation from their target
            for member in qualified_members:
                # Collect all assignment variables for this member
                member_assignments = [
                    self.x[member.id, role, day]
                    for role in self.data.roles
                    for day in self.data.duty_days
                    if (member.id, role, day) in self.x
                ]

                if member_assignments:
                    # Track total assignments for this member
                    total_assignments = self.model.NewIntVar(
                        0, total_slots, f"total_assignments_{member.id}"
                    )
                    self.model.Add(total_assignments == sum(member_assignments))
                    member_total_assignment_vars.append(total_assignments)

                    member_target = self.member_targets.get(member.id, 0)
                    if member_target <= 0:
                        continue

                    # Concave fairness reward indexed by the member's *cumulative*
                    # season level, not just this chunk. The first level they have
                    # not yet reached is worth the most, and each later level is
                    # worth less. Because the weight depends on the absolute level
                    # (prior assignments + this chunk), members who fell behind in
                    # earlier chunks get the strongest pull and catch up, while
                    # members already at target get no reward and step aside. This
                    # is what flattens the season-wide spread even though each
                    # chunk is solved independently.
                    prior_load = self.data.prior_assignment_counts.get(member.id, 0)
                    for level in range(prior_load + 1, self.target_cumulative + 1):
                        step = level - prior_load
                        reached = self.model.NewBoolVar(
                            f"fair_level_{member.id}_{level}"
                        )
                        self.model.Add(total_assignments >= step).OnlyEnforceIf(reached)
                        self.model.Add(total_assignments <= step - 1).OnlyEnforceIf(
                            reached.Not()
                        )
                        step_weight = max(
                            FAIRNESS_MIN_STEP_WEIGHT,
                            FAIRNESS_PENALTY_WEIGHT
                            - (level - 1) * FAIRNESS_STEP_DECREMENT,
                        )
                        objective_terms.append(step_weight * reached)

            if member_total_assignment_vars:
                # Soft cap concentration by penalizing the single busiest member's load.
                max_member_load = self.model.NewIntVar(
                    0, total_slots, "max_member_load"
                )
                self.model.AddMaxEquality(max_member_load, member_total_assignment_vars)
                objective_terms.append(
                    -MAX_ASSIGNMENT_CONCENTRATION_WEIGHT * max_member_load
                )

            # Soft constraint 5: Multi-role split balancing per member
            self._add_role_split_balance_soft_constraints(objective_terms)

            # Soft constraint 6: Weekend spacing preference and consistency
            self._add_weekend_spacing_soft_constraints(objective_terms)

        # Set objective: maximize total weighted satisfaction
        self.model.Maximize(sum(objective_terms))
        logger.info(f"Objective function built with {len(objective_terms)} terms")

    def _add_role_split_balance_soft_constraints(self, objective_terms):
        """Penalize drift from preferred role split for multi-role members."""
        if not self.data.duty_days:
            return

        max_days = len(self.data.duty_days)

        for member in self.data.members:
            pref = self.data.preferences.get(member.id)
            if not pref:
                continue

            eligible_roles = [
                role
                for role in self.data.roles
                if self._is_member_eligible_for_role(member, role)
            ]
            if len(eligible_roles) < 2:
                continue

            role_percentages = {
                role: self._get_role_percent(pref, role) for role in eligible_roles
            }
            if all(percent == 0 for percent in role_percentages.values()):
                role_targets = {role: 1 for role in eligible_roles}
            else:
                role_targets = {
                    role: percent
                    for role, percent in role_percentages.items()
                    if percent > 0
                }
                if len(role_targets) < 2:
                    continue

            denominator = sum(role_targets.values())
            role_count_vars = {}

            for role in role_targets:
                role_vars = [
                    self.x[member.id, role, day]
                    for day in self.data.duty_days
                    if (member.id, role, day) in self.x
                ]
                count_var = self.model.NewIntVar(
                    0,
                    max_days,
                    f"role_count_{member.id}_{role}",
                )
                self.model.Add(count_var == sum(role_vars))
                role_count_vars[role] = count_var

            if len(role_count_vars) < 2:
                continue

            prior_by_role = {
                role: self.data.prior_role_counts.get((member.id, role), 0)
                for role in role_targets
            }
            prior_total = sum(prior_by_role.values())
            total_var = self.model.NewIntVar(
                0,
                max_days,
                f"role_count_total_{member.id}",
            )
            self.model.Add(total_var == sum(role_count_vars.values()))

            abs_bound = denominator * (max_days + prior_total)
            for role, target in role_targets.items():
                count_var = role_count_vars.get(role)
                if count_var is None:
                    continue

                deviation = self.model.NewIntVar(
                    -abs_bound,
                    abs_bound,
                    f"role_split_dev_{member.id}_{role}",
                )
                self.model.Add(
                    deviation
                    == denominator * (count_var + prior_by_role[role])
                    - target * (total_var + prior_total)
                )

                abs_deviation = self.model.NewIntVar(
                    0,
                    abs_bound,
                    f"role_split_abs_dev_{member.id}_{role}",
                )
                self.model.AddAbsEquality(abs_deviation, deviation)
                objective_terms.append(-ROLE_SPLIT_BALANCE_WEIGHT * abs_deviation)

    def _add_weekend_spacing_soft_constraints(self, objective_terms):
        """Add soft penalties favoring wider and more consistent weekend spacing.

        Works on per-member *weekend* indicators rather than per-day indicators.
        That is much smaller (members x weekends, not members x days x roles), so
        spacing stays active on full two-month chunks where the previous per-day
        formulation had to be skipped for size reasons.
        """
        if not self.data.duty_days:
            return

        weekend_days: dict[date, list[date]] = {}
        for day in self.data.duty_days:
            if day.weekday() in (5, 6):
                weekend_days.setdefault(_weekend_key(day), []).append(day)
        weekends = sorted(weekend_days)
        if not weekends or (len(weekends) < 2 and not self.data.prior_weekends):
            return

        # member_worked_weekend[member_id][weekend_saturday] = BoolVar that is 1
        # iff the member has any assignment during that weekend.
        member_worked_weekend: dict[int, dict[date, cp_model.IntVar]] = {}
        for member in self.data.members:
            worked = {}
            for weekend in weekends:
                member_vars = [
                    self.x[member.id, role, day]
                    for role in self.data.roles
                    for day in weekend_days[weekend]
                    if (member.id, role, day) in self.x
                ]
                if not member_vars:
                    continue
                worked_var = self.model.NewBoolVar(
                    f"worked_weekend_{member.id}_{weekend}"
                )
                self.model.AddMaxEquality(worked_var, member_vars)
                worked[weekend] = worked_var
            if worked:
                member_worked_weekend[member.id] = worked

        candidate_pair_terms = sum(
            len(worked) * len(WEEKEND_SPACING_PENALTY_BY_LAG_WEEKS)
            for worked in member_worked_weekend.values()
        )
        if candidate_pair_terms > MAX_WEEKEND_SPACING_PAIR_TERMS:
            logger.info(
                "Skipping weekend spacing soft objective for this run: "
                f"{candidate_pair_terms} candidate pair terms exceeds "
                f"{MAX_WEEKEND_SPACING_PAIR_TERMS}"
            )
            return

        member_spacing_burden = {}
        member_spacing_burden_upper_bound = {}

        for member in self.data.members:
            worked = member_worked_weekend.get(member.id)
            if not worked:
                continue

            # prior_weekends also holds the *closing* boundary: an assignment
            # published just after this range can share the anchor of the range's
            # last duty days (a Sunday published after a Saturday-ending range).
            # Spacing must charge that adjacency in both directions, otherwise an
            # in-chunk weekend next to the published one goes unpenalized.
            burden_terms = []
            for weekend in weekends:
                assigned_weekend = worked.get(weekend)
                if assigned_weekend is None:
                    continue

                for lag_weeks, penalty in WEEKEND_SPACING_PENALTY_BY_LAG_WEEKS.items():
                    # History before the range: this weekend sits next to a
                    # weekend the member already served.
                    if (member.id, weekend - timedelta(weeks=lag_weeks)) in (
                        self.data.prior_weekends
                    ):
                        objective_terms.append(-penalty * assigned_weekend)
                        burden_terms.append((penalty, assigned_weekend))
                    if (member.id, weekend) in self.data.prior_weekends:
                        # This weekend is already recorded in prior_weekends
                        # because the member served it in an earlier chunk, so
                        # the carryover branch above charges assignments
                        # landing next to it. Skip the in-chunk repeat pair as
                        # well, or a weekend split across chunks is penalized
                        # twice for the same adjacency.
                        continue

                    later_weekend = weekend + timedelta(weeks=lag_weeks)
                    if (member.id, later_weekend) in self.data.prior_weekends:
                        # History after the range (closing boundary): a weekend
                        # published just after this range sits at the same lag
                        # later than this in-chunk weekend. Prior history has no
                        # in-chunk variable to multiply against, so charge the
                        # adjacency directly on this weekend's variable. Each
                        # (weekend, lag) pair is visited once, so the charge
                        # happens exactly once.
                        objective_terms.append(-penalty * assigned_weekend)
                        burden_terms.append((penalty, assigned_weekend))
                        continue

                    assigned_later = worked.get(later_weekend)
                    if assigned_later is None:
                        continue

                    repeat_pair = self.model.NewBoolVar(
                        f"repeat_weekend_{member.id}_{weekend}_{lag_weeks}w"
                    )
                    self.model.AddMultiplicationEquality(
                        repeat_pair, [assigned_weekend, assigned_later]
                    )

                    # Smaller gaps incur stronger penalties; 3-week repeats are
                    # penalized lightly.
                    objective_terms.append(-penalty * repeat_pair)
                    burden_terms.append((penalty, repeat_pair))

            if burden_terms:
                upper_bound = sum(weight for weight, _ in burden_terms)
                burden = self.model.NewIntVar(
                    0, upper_bound, f"spacing_burden_{member.id}"
                )
                self.model.Add(
                    burden
                    == sum(weight * indicator for weight, indicator in burden_terms)
                )
                member_spacing_burden[member.id] = burden
                member_spacing_burden_upper_bound[member.id] = upper_bound

        # Encourage consistency by minimizing the worst member burden.
        if member_spacing_burden:
            max_upper_bound = max(member_spacing_burden_upper_bound.values())
            max_burden = self.model.NewIntVar(0, max_upper_bound, "spacing_burden_max")

            for burden in member_spacing_burden.values():
                self.model.Add(max_burden >= burden)

            objective_terms.append(-WEEKEND_SPACING_CONSISTENCY_WEIGHT * max_burden)

    def _calculate_preference_weight(self, member: Member, role: str) -> int:
        """
        Calculate preference weight for assigning member to role.

        Implements the same percentage override logic as _is_role_allowed:
        - No preference: 100
        - Single role with 0%: 100
        - All roles 0%: 100
        - Otherwise: actual percentage (0-100)

        Args:
            member: Member object
            role: Role name

        Returns:
            Weight value (0-100, typically)
        """
        pref = self.data.preferences.get(member.id)
        if not pref:
            return 100  # Default weight for members without preferences

        percent = self._get_role_percent(pref, role)

        # Determine full percent-basis roles for member, not just scheduled subset.
        eligible_roles = self._get_member_eligible_percent_roles(member)

        if len(eligible_roles) == 1:
            # Single role: use 100 if percent is 0
            return 100 if percent == 0 else percent

        # Multiple roles: check if all are zero
        all_zero = all(self._get_role_percent(pref, r) == 0 for r in eligible_roles)
        if all_zero:
            return 100  # Treat all as 100

        # Return actual percent
        return percent

    def solve(self, timeout_seconds: float = 30.0) -> dict[str, Any]:
        """
        Build constraint model and solve for optimal duty roster.

        Returns:
            Dict with:
                - 'status': Solver status (OPTIMAL, FEASIBLE, INFEASIBLE, UNKNOWN)
                - 'schedule': List of dicts with {'date': ..., 'slots': {role: member_id}}
                - 'solve_time': Solver runtime in seconds
                - 'objective_value': Final objective value (if solution found)
                - 'diagnostics': Additional solver diagnostics
        """
        logger.info("Starting OR-Tools duty roster scheduler...")

        # Configure solver timeout
        self.solver.parameters.max_time_in_seconds = timeout_seconds

        # Step 1: Create decision variables
        self._create_decision_variables()

        # Step 2: Add hard constraints
        self._add_hard_constraints()

        # Step 3: Add objective function (soft constraints)
        self._add_objective_function()

        # Step 4: Solve
        logger.info("Invoking CP-SAT solver...")
        status = self.solver.Solve(self.model)

        # Step 5: Extract results
        result = self._extract_results(status)

        logger.info(
            f"Solver finished: status={result['status']}, "
            f"time={result['solve_time']:.3f}s, "
            f"objective={result.get('objective_value', 'N/A')}"
        )

        return result

    def _extract_results(self, status) -> dict[str, Any]:
        """
        Extract schedule from solver solution.

        Args:
            status: CpSolverStatus enum value

        Returns:
            Dict with status, schedule, solve_time, objective_value, diagnostics
        """
        status_names = {
            cp_model.OPTIMAL: "OPTIMAL",
            cp_model.FEASIBLE: "FEASIBLE",
            cp_model.INFEASIBLE: "INFEASIBLE",
            cp_model.MODEL_INVALID: "MODEL_INVALID",
            cp_model.UNKNOWN: "UNKNOWN",
        }

        result = {
            "status": status_names.get(status, "UNKNOWN"),  # type: ignore[arg-type]
            "solve_time": self.solver.WallTime(),
            "schedule": [],
            "diagnostics": {
                "num_conflicts": self.solver.NumConflicts(),
                "num_branches": self.solver.NumBranches(),
                "infeasible_hints": [],
            },
        }

        # Only extract schedule if solution found
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            result["objective_value"] = self.solver.ObjectiveValue()
            result["schedule"] = self._build_schedule_from_solution()
        else:
            result["objective_value"] = None
            if result["status"] == "INFEASIBLE":
                if (
                    self.enforce_adjacent_weekend_spacing
                    and self._adjacent_spacing_constraints_added > 0
                    and self._has_adjacent_weekday_pairs()
                    and any(
                        not self._member_allows_weekend_double(member.id)
                        for member in self.data.members
                    )
                ):
                    result["diagnostics"]["infeasible_hints"].append(
                        "Adjacent-weekend same-role spacing constraints may be too strict for available staffing."
                    )
            logger.error(f"Solver failed with status: {result['status']}")

        return result

    def _build_schedule_from_solution(self) -> list[dict[str, Any]]:
        """
        Build schedule list from solver solution.

        Returns:
            List of dicts with {'date': date, 'slots': {role: member_id}, 'diagnostics': {role: None}}
            where diagnostics contains all roles set to None, matching legacy format.
        """
        schedule = []

        for day in self.data.duty_days:
            slots = {}
            for role in self.data.roles:
                # Find which member is assigned to this role on this day
                assigned_member = None
                for member in self.data.members:
                    if (member.id, role, day) in self.x:
                        if self.solver.Value(self.x[member.id, role, day]) == 1:
                            assigned_member = member.id
                            break

                slots[role] = assigned_member

            # Build diagnostics dict with all roles set to None (matching legacy format)
            diagnostics = {role: None for role in self.data.roles}
            schedule.append({"date": day, "slots": slots, "diagnostics": diagnostics})

        return schedule


def extract_scheduling_data(
    year: int | None = None,
    month: int | None = None,
    roles: list[str] | None = None,
    exclude_dates: list[date] | set[date] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> SchedulingData:
    """
    Extract all necessary data from Django ORM for OR-Tools scheduler.

    Args:
        year: Year to schedule (default: current year)
        month: Month to schedule (default: current month)
        roles: List of roles to schedule (default: DEFAULT_ROLES)
        exclude_dates: Dates to exclude from scheduling (e.g., user-removed dates)
        start_date: Optional explicit scheduling range start (inclusive)
        end_date: Optional explicit scheduling range end (inclusive)

    Returns:
        SchedulingData object with all preprocessed scheduling information
    """
    from django.utils.timezone import now

    from duty_roster.roster_generator import (
        DUTY_ROLE_TO_ASSIGNMENT_FIELD,
        count_calendar_months_inclusive,
        get_previous_scheduled_assignment,
        get_weekend_dates_in_range,
        resolve_roster_date_range,
    )
    from members.constants.membership import DEFAULT_ROLES

    today = now().date()

    range_start, range_end = resolve_roster_date_range(
        year=year,
        month=month,
        start_date=start_date,
        end_date=end_date,
    )
    roles = roles if roles is not None else DEFAULT_ROLES
    month_span = count_calendar_months_inclusive(range_start, range_end)

    # Get all weekend dates in range
    all_weekend_dates = get_weekend_dates_in_range(range_start, range_end)

    # Filter by operational season
    from duty_roster.roster_generator import is_within_operational_season

    duty_days = [d for d in all_weekend_dates if is_within_operational_season(d)]

    # Exclude user-removed dates
    if exclude_dates:
        exclude_set = set(exclude_dates)
        duty_days = [d for d in duty_days if d not in exclude_set]

    # Query Django ORM
    active_members_qs = Member.objects.filter(is_active=True)
    members = list(active_members_qs)
    preferences = {
        p.member_id: p for p in DutyPreference.objects.select_related("member").all()
    }
    blackouts = {
        (b.member_id, b.date)
        for b in MemberBlackout.objects.filter(
            date__gte=range_start, date__lte=range_end
        )
    }
    avoidances = {(a.member_id, a.avoid_with_id) for a in DutyAvoidance.objects.all()}
    pairings_qs = DutyPairing.objects.all()
    pairings = set()
    for p in pairings_qs:
        member_id = p.member_id
        pair_with_id = p.pair_with_id
        # Treat pairings as undirected: canonicalize each pair so (A,B) and (B,A)
        # are represented once as (min_id, max_id), matching legacy behavior.
        if member_id is None or pair_with_id is None:
            continue
        if member_id == pair_with_id:
            continue
        a, b = sorted((member_id, pair_with_id))
        pairings.add((a, b))

    # Dynamic-role compatibility mappings used by OR-Tools constraints.
    config = SiteConfiguration.objects.first()
    role_service = RoleResolutionService(site_configuration=config)
    dynamic_enabled = bool(config and config.enable_dynamic_duty_roles)

    role_percent_basis: dict[str, str] = {role: role for role in roles}
    role_eligible_member_ids: dict[str, set[int]] = {}

    if dynamic_enabled:
        role_defs_by_key = {
            role_def.key: role_def
            for role_def in DutyRoleDefinition.objects.filter(
                site_configuration=config,
                is_active=True,
                key__in=roles,
            )
        }

        for role in roles:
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

    # Calculate role scarcity
    from duty_roster.roster_generator import calculate_role_scarcity

    role_scarcity = {}

    def scarcity_role_eligibility(member, role):
        eligible_ids = role_eligible_member_ids.get(role)
        if eligible_ids is not None:
            return member.id in eligible_ids
        return _member_has_role(member, role)

    def scarcity_eligible_percent_fields(member):
        fields = []
        for legacy_role, field_name in ROLE_PERCENT_FIELD_MAP.items():
            if _member_has_role(member, legacy_role):
                fields.append(field_name)
        return sorted(set(fields))

    def scarcity_role_percent_value(pref, role, all_zero):
        if all_zero:
            return 100
        percent_basis_role = role_percent_basis.get(role) or role
        mapped_field = ROLE_PERCENT_FIELD_MAP.get(percent_basis_role)
        if mapped_field:
            return getattr(pref, mapped_field, 0)
        field_name = f"{percent_basis_role}_percent"
        if hasattr(pref, field_name):
            return getattr(pref, field_name, 0)
        return 100

    for role in roles:
        scarcity_data = calculate_role_scarcity(
            members,
            preferences,
            blackouts,
            duty_days,
            role,
            role_eligibility_fn=scarcity_role_eligibility,
            eligible_percent_fields_fn=scarcity_eligible_percent_fields,
            role_percent_value_fn=scarcity_role_percent_value,
        )
        role_scarcity[role] = scarcity_data

    # Determine earliest duty day for staleness calculation
    earliest_duty_day = min(duty_days) if duty_days else today

    prior_assignments = {}
    if duty_days:
        previous_assignment = get_previous_scheduled_assignment(duty_days[0])
        if previous_assignment:
            for role in roles:
                field_name = DUTY_ROLE_TO_ASSIGNMENT_FIELD.get(role)
                if field_name:
                    prior_assignments[role] = getattr(previous_assignment, field_name)

    # Cumulative assignment counts already scheduled earlier in the season. This
    # lets chunked season generation balance total load: later chunks see who has
    # already served and give them fewer slots.
    prior_assignment_counts: dict[int, int] = {}
    prior_role_counts: dict[tuple[int, str], int] = {}
    prior_weekends: set[tuple[int, date]] = set()
    if duty_days:
        season_start = date(range_start.year, 1, 1)
        prior_rows = list(
            DutyAssignment.objects.filter(
                date__gte=season_start, date__lt=range_start, is_scheduled=True
            )
        )
        role_fields = {
            role: field_name
            for role in roles
            if (field_name := DUTY_ROLE_TO_ASSIGNMENT_FIELD.get(role))
        }
        # Merge both assignment representations per (assignment, role),
        # preferring the normalized row exactly like
        # DutyAssignment.get_member_for_role(): a row's member wins even when
        # the legacy field holds someone else, and a row with a cleared member
        # suppresses the legacy fallback. Counting one member per pair also
        # keeps rows mirrored onto legacy fields from being counted twice.
        normalized_member_by_row = {}
        for assignment_id, role_key, member_id in DutyAssignmentRole.objects.filter(
            assignment__in=prior_rows
        ).values_list("assignment_id", "role_key", "member_id"):
            normalized_member_by_row[(assignment_id, role_key)] = member_id
        for assignment in prior_rows:
            for role in roles:
                row_key = (assignment.id, role)
                if row_key in normalized_member_by_row:
                    member_id = normalized_member_by_row[row_key]
                elif role in role_fields:
                    member_id = getattr(assignment, role_fields[role])
                else:
                    member_id = None
                if member_id:
                    prior_assignment_counts[member_id] = (
                        prior_assignment_counts.get(member_id, 0) + 1
                    )
                    key = (member_id, role)
                    prior_role_counts[key] = prior_role_counts.get(key, 0) + 1

        # Weekend rest applies across every role, including dynamic roles and
        # assignments outside the current role subset and calendar year. Seed
        # both range boundaries: an assignment published just after the range
        # can share a weekend anchor with the range's last duty days (e.g. a
        # Sunday published after a Saturday-ending range), and the trailing
        # week covers every such collision.
        boundary_rows = list(
            DutyAssignment.objects.filter(
                Q(
                    date__gte=range_start - timedelta(days=22),
                    date__lt=range_start,
                )
                | Q(
                    date__gt=range_end,
                    date__lte=range_end
                    + timedelta(
                        weeks=max(WEEKEND_SPACING_PENALTY_BY_LAG_WEEKS), days=1
                    ),
                ),
                is_scheduled=True,
            )
        )
        all_role_fields = [
            f"{name}_id" for name in DutyAssignment.LEGACY_ROLE_TO_FIELD.values()
        ]
        # Resolve the effective members here too, with normalized rows winning
        # exactly like the cumulative counts above: a stale legacy field must
        # not bar a member the row already replaced. Weekend rest applies
        # across every role, so a row on a role outside the current subset still
        # contributes its member.
        #
        # Merge per role: null rows shadow only their matching legacy field.
        members_by_row: dict[int, dict[str, int | None]] = {}
        for assignment_id, role_key, member_id in DutyAssignmentRole.objects.filter(
            assignment__in=boundary_rows
        ).values_list("assignment_id", "role_key", "member_id"):
            members_by_row.setdefault(assignment_id, {})[role_key] = member_id
        for assignment in boundary_rows:
            if assignment.date.weekday() not in (5, 6):
                continue
            anchor = _weekend_key(assignment.date)
            row_members = members_by_row.get(assignment.id, {})
            member_ids = {member_id for member_id in row_members.values() if member_id}
            shadowed_fields = {
                f"{field_name}_id"
                for role_key, field_name in DutyAssignment.LEGACY_ROLE_TO_FIELD.items()
                if role_key in row_members
            }
            member_ids.update(
                member_id
                for field_name in all_role_fields
                if field_name not in shadowed_fields
                and (member_id := getattr(assignment, field_name))
            )
            for member_id in member_ids:
                prior_weekends.add((member_id, anchor))

    return SchedulingData(
        members=members,
        duty_days=duty_days,
        roles=roles,
        preferences=preferences,
        blackouts=blackouts,
        avoidances=avoidances,
        pairings=pairings,
        role_scarcity=role_scarcity,
        earliest_duty_day=earliest_duty_day,
        role_eligible_member_ids=role_eligible_member_ids,
        role_percent_basis=role_percent_basis,
        month_span=month_span,
        prior_assignments=prior_assignments,
        prior_assignment_counts=prior_assignment_counts,
        prior_role_counts=prior_role_counts,
        prior_weekends=prior_weekends,
    )


def generate_roster_ortools(
    year: int | None = None,
    month: int | None = None,
    roles: list[str] | None = None,
    exclude_dates: list[date] | set[date] | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    timeout_seconds: float = 30.0,
) -> list[dict[str, Any]]:
    """
    Generate duty roster using OR-Tools constraint programming solver.

    This is the main entry point for Phase 2 OR-Tools scheduler, compatible with
    the legacy generate_roster() interface.

    Args:
        year: Year to schedule (default: current year)
        month: Month to schedule (default: current month)
        roles: List of roles to schedule (default: DEFAULT_ROLES)
        exclude_dates: Dates to exclude from scheduling
        start_date: Optional explicit scheduling range start (inclusive)
        end_date: Optional explicit scheduling range end (inclusive)
        timeout_seconds: Solver timeout (default: 30 seconds)

    Returns:
        List of dicts with:
            - 'date': datetime.date for duty day
            - 'slots': {role: member_id} mapping
            - 'diagnostics': Per-slot diagnostic info (None if filled, dict if empty)

    Raises:
        RuntimeError: If solver fails to find solution
    """
    # Extract data from Django ORM
    data = extract_scheduling_data(
        year,
        month,
        roles,
        exclude_dates,
        start_date=start_date,
        end_date=end_date,
    )

    # First pass: strict model
    scheduler = DutyRosterScheduler(data)
    result = scheduler.solve(timeout_seconds=timeout_seconds)

    # Second pass fallback: if strict model is infeasible, retry with repeat
    # hard constraints relaxed to salvage a feasible OR-Tools schedule.
    if result["status"] == "INFEASIBLE":
        logger.warning(
            "OR-Tools strict model infeasible; retrying with relaxed repeat constraints "
            "(anti-repeat and adjacent-weekend spacing disabled)."
        )
        relaxed_scheduler = DutyRosterScheduler(
            data,
            enforce_anti_repeat=False,
            enforce_adjacent_weekend_spacing=False,
        )
        relaxed_result = relaxed_scheduler.solve(timeout_seconds=timeout_seconds)
        if relaxed_result["status"] in ("OPTIMAL", "FEASIBLE"):
            logger.warning(
                "OR-Tools recovered with relaxed repeat constraints; returning feasible schedule."
            )
            return relaxed_result["schedule"]

        # Keep latest diagnostics for downstream error handling/logging.
        result = relaxed_result

    # Check solver status
    if result["status"] not in ("OPTIMAL", "FEASIBLE"):
        hint_text = ""
        hints = result.get("diagnostics", {}).get("infeasible_hints", [])
        if hints:
            hint_text = f" Hint: {hints[0]}"

        logger.warning(
            f"OR-Tools scheduler found no feasible schedule: status={result['status']}, "
            f"diagnostics={result['diagnostics']}"
        )
        raise RuntimeError(
            f"OR-Tools solver failed with status: {result['status']}. "
            f"Falling back to legacy algorithm may be required.{hint_text}"
        )

    return result["schedule"]
