"""
Unit tests for roster generation with smart prioritization and diagnostics.

Tests for Issue #616: Roster generation improvements including default eligibility,
role scarcity prioritization, and diagnostic output.
"""

import random
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import pytest

import duty_roster.roster_generator as roster_generator_module
from duty_roster.models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyPreference,
    DutyRoleDefinition,
    MemberBlackout,
)
from duty_roster.ortools_scheduler import generate_roster_ortools
from duty_roster.roster_generator import (
    calculate_role_scarcity,
    clear_operational_season_cache,
    diagnose_empty_slot,
    generate_roster,
    generate_roster_legacy,
)
from members.models import Member
from siteconfig.models import SiteConfiguration


@pytest.fixture
def roster_weekend():
    """Use fixed roster dates with no season bounds cached by other tests."""
    clear_operational_season_cache()
    yield date(2026, 3, 7), date(2026, 3, 8)
    clear_operational_season_cache()


@pytest.mark.django_db
class TestRosterGenerationDefaults:
    """Test that members without DutyPreference are treated as eligible."""

    def test_member_without_preference_is_eligible(self, roster_weekend):
        """Members with no DutyPreference should be eligible with default constraints."""
        start, end = roster_weekend
        # Create only one member with a role flag but no preference.
        Member.objects.create(
            username="nopref",
            email="nopref@test.com",
            first_name="No",
            last_name="Pref",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=start - timedelta(days=365),
        )

        roster = generate_roster(roles=["instructor"], start_date=start, end_date=end)

        # Verify roster was generated and member appears in assignments
        assert roster is not None
        assert len(roster) > 0

        # Count how many instructor slots are filled
        filled_slots = sum(
            1 for day in roster if day.get("slots", {}).get("instructor")
        )
        # With only one eligible instructor and no preference restrictions,
        # at least some slots should be filled (not zero)
        assert (
            filled_slots > 0
        ), "Member without DutyPreference should be assigned to instructor slots"

    def test_member_without_preference_respects_blackouts(self):
        """Members without preference should still respect blackouts."""
        member = Member.objects.create(
            username="blackout_test",
            email="blackout@test.com",
            first_name="Black",
            last_name="Out",
            towpilot=True,
            is_active=True,
        )

        # Add blackout for today
        today = date.today()
        MemberBlackout.objects.create(member=member, date=today)

        # Generate roster
        roster = generate_roster(roles=["towpilot"])

        # Find today's entry
        today_entry = None
        for entry in roster:
            if entry["date"] == today:
                today_entry = entry
                break

        # If today is operational, verify member isn't assigned
        if today_entry:
            assert (
                today_entry["slots"].get("towpilot") != member.id
            ), "Blacked-out member should not be assigned"

    def test_legacy_generator_supports_dynamic_role_keys(self, monkeypatch):
        """Legacy path should schedule dynamic role keys via role-resolution mapping."""
        monkeypatch.setattr(
            roster_generator_module,
            "is_within_operational_season",
            lambda _check_date: True,
        )

        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="example.org",
            club_abbreviation="TC",
            enable_dynamic_duty_roles=True,
            use_ortools_scheduler=False,
        )
        DutyRoleDefinition.objects.create(
            site_configuration=config,
            key="am_tow",
            display_name="AM Tow",
            legacy_role_key="towpilot",
            shift_code="am",
            is_active=True,
            sort_order=10,
        )

        member = Member.objects.create(
            username="dynamic_legacy_tow",
            email="dynamic_legacy_tow@test.com",
            first_name="Dynamic",
            last_name="LegacyTow",
            towpilot=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today() - timedelta(days=365),
        )

        roster = generate_roster(year=2026, month=4, roles=["am_tow"])

        assert roster
        filled_slots = sum(1 for day in roster if day.get("slots", {}).get("am_tow"))
        assert filled_slots > 0
        assert any(day["slots"].get("am_tow") == member.id for day in roster)

    def test_dynamic_subset_respects_multi_role_zero_percent_preference(
        self, monkeypatch
    ):
        """Scheduling a dynamic role subset should still honor explicit 0% among all role capabilities."""
        monkeypatch.setattr(
            roster_generator_module,
            "is_within_operational_season",
            lambda _check_date: True,
        )

        config = SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="example.org",
            club_abbreviation="TC",
            enable_dynamic_duty_roles=True,
            use_ortools_scheduler=False,
        )
        DutyRoleDefinition.objects.create(
            site_configuration=config,
            key="am_tow",
            display_name="AM Tow",
            legacy_role_key="towpilot",
            shift_code="am",
            is_active=True,
            sort_order=10,
        )

        member = Member.objects.create(
            username="dynamic_subset_zero_pref",
            email="dynamic_subset_zero_pref@test.com",
            first_name="Subset",
            last_name="ZeroPref",
            towpilot=True,
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today() - timedelta(days=365),
        )
        DutyPreference.objects.create(
            member=member,
            towpilot_percent=0,
            instructor_percent=100,
            max_assignments_per_month=8,
        )

        roster = generate_roster(year=2026, month=4, roles=["am_tow"])

        assert roster
        assert all(day.get("slots", {}).get("am_tow") is None for day in roster)


@pytest.mark.django_db
class TestRoleScarcity:
    """Test role scarcity calculation for prioritization."""

    def test_calculate_role_scarcity_basic(self):
        """Role scarcity should prioritize roles with fewer available members."""
        # Create members with different role flags
        # Note: membership_status must be set to an active status for is_active to be True
        Member.objects.create(
            username="inst1",
            email="inst1@test.com",
            first_name="I",
            last_name="One",
            instructor=True,
            membership_status="Full Member",
        )
        Member.objects.create(
            username="inst2",
            email="inst2@test.com",
            first_name="I",
            last_name="Two",
            instructor=True,
            membership_status="Full Member",
        )
        Member.objects.create(
            username="tow1",
            email="tow1@test.com",
            first_name="T",
            last_name="One",
            towpilot=True,
            membership_status="Full Member",
        )

        members = Member.objects.filter(is_active=True)
        prefs = {}
        blackouts = set()

        today = date.today()
        operational_dates = [today + timedelta(days=i) for i in range(7)]

        # Calculate scarcity for towpilot role
        scarcity = calculate_role_scarcity(
            members, prefs, blackouts, operational_dates, "towpilot"
        )

        # Towpilot should show scarcity data
        assert "scarcity_score" in scarcity
        assert "total_members" in scarcity
        assert scarcity["total_members"] == 1  # Only one towpilot

        # Calculate scarcity for instructor role
        scarcity_instructor = calculate_role_scarcity(
            members, prefs, blackouts, operational_dates, "instructor"
        )

        # Instructor should have more members available
        assert scarcity_instructor["total_members"] == 2  # Two instructors


@pytest.mark.django_db
class TestDiagnostics:
    """Test diagnostic output for empty slots."""

    def test_diagnose_empty_slot_basic(self):
        """Diagnostics should identify why slots can't be filled."""
        member = Member.objects.create(
            username="diag_test",
            email="diag@test.com",
            first_name="Diag",
            last_name="Test",
            duty_officer=True,
            membership_status="Full Member",
        )

        # Create preference with dont_schedule=True
        DutyPreference.objects.create(member=member, dont_schedule=True)

        members = Member.objects.filter(is_active=True)
        prefs = {m.id: DutyPreference.objects.filter(member=m).first() for m in members}
        blackouts = set()
        avoidances = set()
        assignments = defaultdict(int)
        assigned_today = set()

        diagnostic = diagnose_empty_slot(
            "duty_officer",
            date.today(),
            members,
            prefs,
            blackouts,
            avoidances,
            assignments,
            assigned_today,
        )

        assert "reasons" in diagnostic
        assert "summary" in diagnostic
        assert "dont_schedule" in diagnostic["reasons"]
        assert len(diagnostic["reasons"]["dont_schedule"]) > 0

    def test_diagnose_empty_slot_with_anti_repeat(self):
        """Diagnostics should track anti-repeat constraint."""
        member = Member.objects.create(
            username="repeat_test",
            email="repeat@test.com",
            first_name="Repeat",
            last_name="Test",
            instructor=True,
            membership_status="Full Member",
        )

        members = Member.objects.filter(is_active=True)
        prefs = {}
        blackouts = set()
        avoidances = set()
        assignments = defaultdict(int)
        assigned_today = set()
        last_assigned = {"instructor": member.id}

        diagnostic = diagnose_empty_slot(
            "instructor",
            date.today(),
            members,
            prefs,
            blackouts,
            avoidances,
            assignments,
            assigned_today,
            last_assigned,
        )

        assert "assigned_yesterday" in diagnostic["reasons"]
        assert len(diagnostic["reasons"]["assigned_yesterday"]) > 0


@pytest.mark.django_db
class TestRosterGeneration:
    """Test full roster generation with new features."""

    def test_generate_roster_returns_diagnostics(self, roster_weekend):
        """Generated roster should include diagnostics for each day."""
        # Create basic member with role
        Member.objects.create(
            username="gen_test",
            email="gen@test.com",
            first_name="Gen",
            last_name="Test",
            instructor=True,
            towpilot=True,
            is_active=True,
        )

        start, end = roster_weekend
        roster = generate_roster(
            roles=["instructor", "towpilot"], start_date=start, end_date=end
        )

        assert roster is not None
        assert len(roster) > 0

        # Each entry should have diagnostics
        for entry in roster:
            assert "date" in entry
            assert "slots" in entry
            assert "diagnostics" in entry
            assert isinstance(entry["diagnostics"], dict)


@pytest.mark.django_db
class TestFractionalRangeCapParity:
    """Parity tests for fractional monthly caps across scheduler implementations."""

    def _create_members(self):
        target = Member.objects.create(
            username="fractional_target",
            email="fractional_target@test.com",
            first_name="Fractional",
            last_name="Target",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )
        DutyPreference.objects.create(member=target, max_assignments_per_month=0.5)

        for i in range(6):
            member = Member.objects.create(
                username=f"fractional_other_{i}",
                email=f"fractional_other_{i}@test.com",
                first_name="Other",
                last_name=f"Member{i}",
                instructor=True,
                is_active=True,
                membership_status="Full Member",
                joined_club=date.today(),
            )
            DutyPreference.objects.create(member=member, max_assignments_per_month=9)

        return target

    @pytest.mark.parametrize(
        "start_date,end_date,expected_cap",
        [
            (date(2026, 3, 1), date(2026, 3, 31), 1),
            (date(2026, 3, 1), date(2026, 4, 30), 1),
            (date(2026, 3, 1), date(2026, 5, 31), 2),
        ],
    )
    def test_fractional_cap_applies_to_both_schedulers(
        self, start_date, end_date, expected_cap
    ):
        target = self._create_members()

        legacy = generate_roster_legacy(
            roles=["instructor"],
            start_date=start_date,
            end_date=end_date,
        )
        ortools = generate_roster_ortools(
            roles=["instructor"],
            start_date=start_date,
            end_date=end_date,
        )

        legacy_count = sum(
            1
            for entry in legacy
            if entry.get("slots", {}).get("instructor") == target.id
        )
        ortools_count = sum(
            1
            for entry in ortools
            if entry.get("slots", {}).get("instructor") == target.id
        )

        assert legacy_count <= expected_cap
        assert ortools_count <= expected_cap

    @pytest.mark.django_db
    def test_ortools_no_preference_default_cap_matches_legacy(self):
        primary = Member.objects.create(
            username="nopref_primary",
            email="nopref_primary@test.com",
            first_name="NoPref",
            last_name="Primary",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )
        Member.objects.create(
            username="nopref_secondary",
            email="nopref_secondary@test.com",
            first_name="NoPref",
            last_name="Secondary",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        random.seed(42)
        legacy = generate_roster_legacy(
            roles=["instructor"],
            start_date=date(2026, 3, 1),
            end_date=date(2026, 5, 31),
        )
        random.seed(42)
        ortools = generate_roster_ortools(
            roles=["instructor"],
            start_date=date(2026, 3, 1),
            end_date=date(2026, 5, 31),
        )

        legacy_count = sum(
            1
            for entry in legacy
            if entry.get("slots", {}).get("instructor") == primary.id
        )
        ortools_count = sum(
            1
            for entry in ortools
            if entry.get("slots", {}).get("instructor") == primary.id
        )

        assert legacy_count > 2
        assert ortools_count > 2


@pytest.mark.django_db
class TestLegacyWeekendDoubleOptOut:
    """The legacy scheduler must honour the weekend-double opt-out.

    When OR-Tools finds a roster infeasible, generate_roster() falls back to
    the legacy scheduler. That fallback used to ignore DutyPreference
    .allow_weekend_double entirely, silently booking opted-out members onto
    both Saturday and Sunday of the same weekend.
    """

    def _create_dual_member(self, username, allow_weekend_double):
        member = Member.objects.create(
            username=username,
            email=f"{username}@test.com",
            first_name="Dual",
            last_name="Qualified",
            instructor=True,
            towpilot=True,
            is_active=True,
            membership_status="Full Member",
        )
        DutyPreference.objects.create(
            member=member,
            instructor_percent=100,
            towpilot_percent=100,
            max_assignments_per_month=9,
            allow_weekend_double=allow_weekend_double,
        )
        return member

    def _generate_weekend_roster(self):
        # 2026-03-07 is a Saturday, 2026-03-08 the following Sunday. Clear
        # the season cache so leftover config from other tests cannot filter
        # these dates out; with no SiteConfiguration all dates are in season.
        clear_operational_season_cache()
        return generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 3, 7),
            end_date=date(2026, 3, 8),
        )

    def _assigned_days(self, roster, member):
        return {
            entry["date"]
            for entry in roster
            if member.id in entry.get("slots", {}).values()
        }

    def test_opted_out_members_get_at_most_one_weekend_assignment(self):
        # Two dual-qualified members covering two roles, both opted out of
        # weekend doubles. Without the fix the legacy consecutive-role rule
        # rotates them through both roles and books each onto both days.
        first = self._create_dual_member("weekend_optout_1", False)
        second = self._create_dual_member("weekend_optout_2", False)
        roster = self._generate_weekend_roster()
        for member in (first, second):
            assigned_days = self._assigned_days(roster, member)
            assert len(assigned_days) <= 1, (
                f"{member.username} opted out of weekend doubles but was "
                f"assigned to {sorted(assigned_days)}"
            )

    def test_opted_in_members_may_work_both_weekend_days(self):
        first = self._create_dual_member("weekend_double_1", True)
        second = self._create_dual_member("weekend_double_2", True)
        roster = self._generate_weekend_roster()
        both_days = {date(2026, 3, 7), date(2026, 3, 8)}
        for member in (first, second):
            assert self._assigned_days(roster, member) == both_days


@pytest.mark.django_db
class TestLegacyWeekendAnchorSeed:
    """The legacy scheduler must honour persisted assignments at range edges.

    The weekend-double tracker used to start empty, so when ranges are
    scheduled back-to-back a member who served on the Saturday before a
    range starts could be re-booked on the Sunday inside that range —
    including by swapping roles. The tracker is now seeded from persisted
    assignments in the opening weekend, reading both the legacy assignment
    fields and the normalized role rows.
    """

    def _create_dual_member(self, username, allow_weekend_double=False):
        member = Member.objects.create(
            username=username,
            email=f"{username}@test.com",
            first_name="Dual",
            last_name="Qualified",
            instructor=True,
            towpilot=True,
            is_active=True,
            membership_status="Full Member",
        )
        DutyPreference.objects.create(
            member=member,
            instructor_percent=100,
            towpilot_percent=100,
            max_assignments_per_month=9,
            allow_weekend_double=allow_weekend_double,
        )
        return member

    def test_persisted_opening_weekend_blocks_opted_out_members(self):
        # Saturday 2026-02-28 precedes the range but shares its weekend
        # anchor with Sunday 2026-03-01. The first member is persisted via
        # the legacy instructor field, the second via a normalized role row.
        first = self._create_dual_member("seed_optout_1")
        second = self._create_dual_member("seed_optout_2")
        persisted = DutyAssignment.objects.create(
            date=date(2026, 2, 28),
            instructor=first,
            is_scheduled=True,
        )
        DutyAssignmentRole.objects.create(
            assignment=persisted, role_key="towpilot", member=second
        )

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 3, 1),
            end_date=date(2026, 3, 8),
        )

        sunday_slots = next(
            entry["slots"] for entry in roster if entry["date"] == date(2026, 3, 1)
        )
        for member in (first, second):
            assert member.id not in sunday_slots.values(), (
                f"{member.username} served on Saturday 2026-02-28 but was "
                "re-booked on Sunday 2026-03-01 of the same weekend"
            )

        # The seed must not block the later weekends of the range.
        for member in (first, second):
            assigned_later = any(
                entry["date"] > date(2026, 3, 1)
                and member.id in entry["slots"].values()
                for entry in roster
            )
            assert (
                assigned_later
            ), f"{member.username} was never scheduled after the seed weekend"

    def test_persisted_opening_weekend_allows_opted_in_member(self):
        member = self._create_dual_member("seed_optin_1", allow_weekend_double=True)
        DutyAssignment.objects.create(
            date=date(2026, 2, 28),
            instructor=member,
            is_scheduled=True,
        )

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 3, 1),
            end_date=date(2026, 3, 1),
        )

        sunday = next(entry for entry in roster if entry["date"] == date(2026, 3, 1))
        assert member.id in sunday["slots"].values(), (
            "an opted-in member should still be bookable on the Sunday "
            "after serving the anchored Saturday"
        )

    def test_published_closing_weekend_blocks_opted_out_member(self):
        # Sunday 2026-03-01 follows the February range being generated but
        # shares its weekend anchor with Saturday 2026-02-28. The closing
        # boundary seed must reject the published member for February 28.
        member = self._create_dual_member("closing_optout_1")
        DutyAssignment.objects.create(
            date=date(2026, 3, 1),
            instructor=member,
            is_scheduled=True,
        )

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 2, 1),
            end_date=date(2026, 2, 28),
        )

        feb28_slots = next(
            entry["slots"] for entry in roster if entry["date"] == date(2026, 2, 28)
        )
        assert member.id not in feb28_slots.values(), (
            "an opted-out member published on Sunday 2026-03-01 must not also "
            "be booked on Saturday 2026-02-28 of the same weekend anchor"
        )

    def test_closing_seed_prefers_normalized_rows_over_legacy_fields(self):
        # The normalized row wins over a stale legacy field, and a cleared row
        # shadows its legacy field, mirroring get_member_for_role(). The member
        # named only by a stale legacy field must not be blocked.
        # One assignment carries a stale legacy instructor field; the
        # normalized row for the same role names a different member. The row
        # must win, leaving the legacy member bookable.
        replaced_by_row = self._create_dual_member("seed_norm_win")
        stale_legacy = self._create_dual_member("seed_stale_legacy")
        closing = DutyAssignment.objects.create(
            date=date(2026, 3, 1),
            instructor=stale_legacy,
            is_scheduled=True,
        )
        DutyAssignmentRole.objects.filter(
            assignment=closing, role_key="instructor"
        ).update(member=replaced_by_row)

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 2, 1),
            end_date=date(2026, 2, 28),
        )

        feb28_slots = next(
            entry["slots"] for entry in roster if entry["date"] == date(2026, 2, 28)
        )
        assert replaced_by_row.id not in feb28_slots.values(), (
            "the normalized row member published on 2026-03-01 must be blocked "
            "from Saturday 2026-02-28"
        )
        assert stale_legacy.id in feb28_slots.values(), (
            "a member named only by a superseded legacy field must stay "
            "bookable once the row has replaced them"
        )

    def test_closing_seed_cleared_row_shadows_legacy_field(self):
        # DutyAssignment.date is unique, so this needs its own assignment: a row
        # whose member was cleared must still suppress the legacy field rather
        # than resurrect the member the row replaced. Suppression means the
        # member is no longer committed to the boundary weekend, so they stay
        # bookable; a single-day range keeps that deterministic (over a full
        # month the per-month cap could exhaust the slots before Feb 28).
        shadowed = self._create_dual_member("seed_legacy_shadow")

        cleared = DutyAssignment.objects.create(
            date=date(2026, 3, 1),
            instructor=shadowed,
            is_scheduled=True,
        )
        DutyAssignmentRole.objects.filter(
            assignment=cleared, role_key="instructor"
        ).update(member=None)

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 2, 28),
            end_date=date(2026, 2, 28),
        )

        feb28_slots = next(
            entry["slots"] for entry in roster if entry["date"] == date(2026, 2, 28)
        )
        assert shadowed.id in feb28_slots.values(), (
            "a cleared row shadows its legacy field: the member the row "
            "replaced is no longer committed to the 2026-02-28 weekend and "
            "must stay bookable"
        )

    def test_closing_seed_unrelated_row_keeps_legacy_member(self):
        # A normalized row for one role must not discard a legacy-only member
        # of another role on the same boundary assignment; ortools_scheduler
        # merges per role for exactly this reason.
        legacy_only = self._create_dual_member("seed_unrelated_legacy")
        row_member = self._create_dual_member("seed_unrelated_row")
        closing = DutyAssignment.objects.create(
            date=date(2026, 3, 1),
            is_scheduled=True,
        )
        # Set the legacy field via queryset.update so no row is mirrored: the
        # legacy field is the only record for the instructor role, while a row
        # exists for an unrelated role.
        DutyAssignment.objects.filter(pk=closing.pk).update(instructor=legacy_only)
        DutyAssignmentRole.objects.create(
            assignment=closing, role_key="towpilot", member=row_member
        )

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 2, 28),
            end_date=date(2026, 2, 28),
        )

        feb28_slots = next(
            entry["slots"] for entry in roster if entry["date"] == date(2026, 2, 28)
        )
        assert legacy_only.id not in feb28_slots.values(), (
            "a legacy-only member on a boundary assignment carrying an "
            "unrelated role row must still block Saturday 2026-02-28"
        )
        assert (
            row_member.id not in feb28_slots.values()
        ), "the normalized row member must block Saturday 2026-02-28"

    def test_regeneration_ignores_assignments_inside_the_range(self):
        # Regenerating a published weekend must not reject the members that
        # the publish is about to replace: assignments inside the requested
        # range are excluded from the seed, so the opening weekend stays
        # bookable for them.
        member = self._create_dual_member("regen_optout_1")
        DutyAssignment.objects.create(
            date=date(2026, 3, 7),
            instructor=member,
            is_scheduled=True,
        )

        clear_operational_season_cache()
        roster = generate_roster_legacy(
            roles=["instructor", "towpilot"],
            start_date=date(2026, 3, 7),
            end_date=date(2026, 3, 8),
        )

        assigned_days = {
            entry["date"] for entry in roster if member.id in entry["slots"].values()
        }
        assert assigned_days == {date(2026, 3, 7)}, (
            "the member of an assignment being replaced should still be "
            "bookable on the regenerated Saturday; only the weekend-double "
            "rule may block the Sunday of the same anchor"
        )


@pytest.mark.django_db
class TestTenantDefaultCapParity:
    """Both generators cap a member without a preference at the tenant default.

    The default is ``SiteConfiguration.duty_default_max_assignments_per_month``.
    """

    @pytest.fixture(autouse=True)
    def _fresh_roster_caches(self):
        # The default cap and the operational season bounds are cached
        # outside the test transaction.
        clear_operational_season_cache()
        yield
        clear_operational_season_cache()

    def _config(self, default_cap):
        return SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="example.org",
            club_abbreviation="TC",
            duty_default_max_assignments_per_month=default_cap,
        )

    def _instructor(self, username):
        return Member.objects.create(
            username=username,
            email=f"{username}@test.com",
            first_name="Cap",
            last_name=username.title(),
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date(2020, 1, 1),
        )

    @staticmethod
    def _count(roster, member):
        return sum(
            1
            for entry in roster
            if entry.get("slots", {}).get("instructor") == member.id
        )

    @pytest.mark.parametrize(
        "default_cap,end_date,expected_cap",
        [
            # One month at 1 a month.
            (1, date(2026, 6, 30), 1),
            # Two months at 1 a month: the cap scales with the month span.
            (1, date(2026, 7, 31), 2),
            # Two months at 3 a month.
            (3, date(2026, 7, 31), 6),
        ],
    )
    def test_legacy_sole_no_preference_member_stops_at_tenant_default(
        self, default_cap, end_date, expected_cap
    ):
        self._config(default_cap)
        member = self._instructor("nopref")
        assert not DutyPreference.objects.filter(member=member).exists()

        legacy = generate_roster_legacy(
            roles=["instructor"], start_date=date(2026, 6, 1), end_date=end_date
        )

        # The sole candidate is taken until the cap stops it, so the count is
        # exact rather than merely bounded.
        assert self._count(legacy, member) == expected_cap

    def test_both_generators_apply_the_same_tenant_default(self):
        """Eight slots, eight members without preferences, a default of 1.

        June 2026 has eight weekend days. With the tenant default of 1 the
        only complete roster gives every member exactly one day, so OR-Tools
        must produce it, and the legacy generator may never exceed one.
        """
        self._config(1)
        members = [self._instructor(f"nopref{i}") for i in range(8)]
        assert DutyPreference.objects.count() == 0
        start_date, end_date = date(2026, 6, 1), date(2026, 6, 30)

        legacy = generate_roster_legacy(
            roles=["instructor"], start_date=start_date, end_date=end_date
        )
        ortools = generate_roster_ortools(
            roles=["instructor"], start_date=start_date, end_date=end_date
        )

        assert len(legacy) == len(ortools) == 8
        assert [self._count(ortools, m) for m in members] == [1] * 8
        legacy_counts = [self._count(legacy, m) for m in members]
        assert max(legacy_counts) <= 1
        assert sum(legacy_counts) > 0

    def test_zero_tenant_default_blocks_no_preference_member_in_legacy(self):
        """A tenant default of 0 means no assignments without a preference."""
        self._config(0)
        member = self._instructor("nopref_zero")

        legacy = generate_roster_legacy(
            roles=["instructor"],
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 30),
        )

        assert len(legacy) > 0
        assert self._count(legacy, member) == 0

    def test_explicit_preferences_are_not_replaced_by_tenant_default(self):
        """Numeric, fractional and zero rates, suspension and blackouts still win."""
        self._config(1)
        start_date, end_date = date(2026, 6, 1), date(2026, 8, 31)
        numeric = self._instructor("numeric")
        DutyPreference.objects.create(member=numeric, max_assignments_per_month=2)
        fractional = self._instructor("fractional")
        DutyPreference.objects.create(
            member=fractional, max_assignments_per_month=Decimal("0.5")
        )
        zero = self._instructor("zero")
        DutyPreference.objects.create(member=zero, max_assignments_per_month=0)
        suspended = self._instructor("suspended")
        DutyPreference.objects.create(
            member=suspended, max_assignments_per_month=9, scheduling_suspended=True
        )
        nopref = self._instructor("nopref_blackout")
        blackout_day = date(2026, 6, 6)
        MemberBlackout.objects.create(member=nopref, date=blackout_day)

        legacy = generate_roster_legacy(
            roles=["instructor"], start_date=start_date, end_date=end_date
        )

        # Three months: 2/month -> 6, 0.5/month -> ceil(1.5) = 2, default 1 -> 3.
        assert self._count(legacy, numeric) <= 6
        assert self._count(legacy, numeric) > 3
        assert self._count(legacy, fractional) <= 2
        assert self._count(legacy, zero) == 0
        assert self._count(legacy, suspended) == 0
        assert self._count(legacy, nopref) <= 3
        blackout_entry = next(e for e in legacy if e["date"] == blackout_day)
        assert blackout_entry["slots"].get("instructor") != nopref.id

    def test_legacy_passes_a_tenant_default_above_eight_through_unreduced(
        self, monkeypatch
    ):
        """A tenant default of 10 reaches the cap calculation as 10.

        The roster itself cannot show this: a member without a preference gets
        at most one day per weekend, so at most five a month, whatever the
        cap. The test therefore records what the generator hands to
        ``calculate_assignment_cap``. Two members fill every slot, so no
        empty-slot diagnostic adds a call of its own, and with no preference
        rows the default is the only cap computed.
        """
        self._config(10)
        members = [self._instructor(f"nopref{i}") for i in range(2)]
        calls = []
        real_cap = roster_generator_module.calculate_assignment_cap

        def recording_cap(monthly_limit, *args, **kwargs):
            calls.append(monthly_limit)
            return real_cap(monthly_limit, *args, **kwargs)

        monkeypatch.setattr(
            roster_generator_module, "calculate_assignment_cap", recording_cap
        )

        legacy = generate_roster_legacy(
            roles=["instructor"],
            start_date=date(2026, 6, 1),
            end_date=date(2026, 6, 30),
        )

        assert calls
        assert set(calls) == {10}
        # Each weekend takes both members, one day each.
        assert [self._count(legacy, m) for m in members] == [4, 4]


class TestDefaultCapCacheIsolation:
    """The cached tenant default does not carry from one test to the next.

    The value lives in the Django cache, outside the test transaction, so the
    autouse fixture in ``duty_roster/conftest.py`` deletes it around each test.
    """

    @pytest.mark.parametrize("step", ["before the test", "after the test"])
    def test_conftest_fixture_deletes_a_cached_default(self, step):
        from django.core.cache import cache

        from duty_roster.conftest import _fresh_default_cap_cache

        key = roster_generator_module.DEFAULT_MAX_ASSIGNMENTS_CACHE_KEY
        # ``__wrapped__`` is the plain generator function under the fixture.
        fixture = _fresh_default_cap_cache.__wrapped__()

        if step == "before the test":
            cache.set(key, 3)
            next(fixture)
        else:
            next(fixture)
            cache.set(key, 3)
            next(fixture, None)

        assert cache.get(key) is None
