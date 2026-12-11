"""
Unit tests for roster generation with smart prioritization and diagnostics.

Tests for Issue #616: Roster generation improvements including default eligibility,
role scarcity prioritization, and diagnostic output.
"""

import random
from collections import defaultdict
from datetime import date, timedelta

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


@pytest.mark.django_db
class TestRosterGenerationDefaults:
    """Test that members without DutyPreference are treated as eligible."""

    def test_member_without_preference_is_eligible(self):
        """Members with no DutyPreference should be eligible with default constraints."""
        # Create only one member with role flag but no preference (deterministic test)
        Member.objects.create(
            username="nopref",
            email="nopref@test.com",
            first_name="No",
            last_name="Pref",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today() - timedelta(days=365),
        )

        # Generate roster for current month with only instructor role
        roster = generate_roster(roles=["instructor"])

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

    def test_legacy_generator_supports_dynamic_role_keys(self):
        """Legacy path should schedule dynamic role keys via role-resolution mapping."""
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

    def test_generate_roster_returns_diagnostics(self):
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

        roster = generate_roster(roles=["instructor", "towpilot"])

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
