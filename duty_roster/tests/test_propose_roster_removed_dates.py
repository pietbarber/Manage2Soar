"""
Tests for Issue #618: Roll Again should remember which dates have been removed.

Verifies that when a user removes dates from a proposed roster, those dates
stay removed when clicking Roll Again, and can be restored with Restore All Dates.
"""

import re
from datetime import date

import pytest
from django.urls import reverse

from duty_roster.models import DutyAssignment, DutyPreference
from duty_roster.roster_generator import (
    calculate_assignment_cap,
    clear_operational_season_cache,
    generate_roster,
    resolve_roster_date_range,
)
from logsheet.models import Airfield
from members.models import Member
from siteconfig.models import SiteConfiguration


@pytest.mark.django_db
class TestGenerateRosterExcludeDates:
    """Test that generate_roster respects the exclude_dates parameter."""

    @pytest.fixture(autouse=True)
    def setup_operational_season(self):
        """Clear cache for reliable testing - missing SiteConfiguration defaults to year-round."""
        clear_operational_season_cache()
        yield
        clear_operational_season_cache()

    def test_exclude_dates_removes_dates_from_output(self):
        """Dates in exclude_dates should not appear in generated roster."""
        Member.objects.create(
            username="test_exc",
            email="test@test.com",
            first_name="Test",
            last_name="Exclude",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        # Generate full roster for a known month with predictable weekends
        full_roster = generate_roster(year=2026, month=3, roles=["instructor"])
        assert full_roster and len(full_roster) > 0

        # Pick the first date to exclude
        date_to_exclude = full_roster[0]["date"]

        # Regenerate with that date excluded
        filtered_roster = generate_roster(
            year=2026, month=3, roles=["instructor"], exclude_dates=[date_to_exclude]
        )

        # The excluded date should not be in the filtered roster
        filtered_dates = [entry["date"] for entry in filtered_roster]
        assert date_to_exclude not in filtered_dates

        # The filtered roster should be shorter
        assert len(filtered_roster) == len(full_roster) - 1

    def test_exclude_multiple_dates(self):
        """Multiple dates can be excluded at once."""
        Member.objects.create(
            username="test_multi",
            email="multi@test.com",
            first_name="Multi",
            last_name="Test",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        full_roster = generate_roster(year=2026, month=3, roles=["instructor"])
        assert len(full_roster) >= 2

        dates_to_exclude = [full_roster[0]["date"], full_roster[1]["date"]]
        filtered_roster = generate_roster(
            year=2026, month=3, roles=["instructor"], exclude_dates=dates_to_exclude
        )

        filtered_dates = [entry["date"] for entry in filtered_roster]
        for d in dates_to_exclude:
            assert d not in filtered_dates

        assert len(filtered_roster) == len(full_roster) - 2

    def test_exclude_dates_none_is_noop(self):
        """Passing None for exclude_dates should produce same result as omitting it."""
        Member.objects.create(
            username="test_none",
            email="none@test.com",
            first_name="None",
            last_name="Test",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        roster_default = generate_roster(year=2026, month=3, roles=["instructor"])
        roster_none = generate_roster(
            year=2026, month=3, roles=["instructor"], exclude_dates=None
        )

        assert len(roster_default) == len(roster_none)

    def test_exclude_dates_empty_list_is_noop(self):
        """Passing empty list for exclude_dates should produce same result."""
        Member.objects.create(
            username="test_empty",
            email="empty@test.com",
            first_name="Empty",
            last_name="Test",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        roster_default = generate_roster(year=2026, month=3, roles=["instructor"])
        roster_empty = generate_roster(
            year=2026, month=3, roles=["instructor"], exclude_dates=[]
        )

        assert len(roster_default) == len(roster_empty)

    def test_generate_roster_accepts_arbitrary_date_range(self):
        """Date-range generation should include weekend days across month boundaries."""
        Member.objects.create(
            username="test_range",
            email="range@test.com",
            first_name="Range",
            last_name="Tester",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

        roster = generate_roster(
            roles=["instructor"],
            start_date=date(2026, 3, 28),
            end_date=date(2026, 4, 6),
        )
        roster_dates = {entry["date"] for entry in roster}

        assert date(2026, 3, 28) in roster_dates
        assert date(2026, 3, 29) in roster_dates
        assert date(2026, 4, 4) in roster_dates
        assert date(2026, 4, 5) in roster_dates

    def test_fractional_assignment_cap_rounds_up(self):
        """Fractional monthly limits should convert to integer caps by rounding up."""
        assert calculate_assignment_cap(0.5, 1) == 1
        assert calculate_assignment_cap(0.5, 2) == 1
        assert calculate_assignment_cap(1.25, 2) == 3

    def test_resolve_range_requires_both_explicit_bounds(self):
        """Providing only one explicit bound should fail fast."""
        with pytest.raises(ValueError):
            resolve_roster_date_range(start_date=date(2026, 3, 1))

        with pytest.raises(ValueError):
            resolve_roster_date_range(end_date=date(2026, 3, 31))


@pytest.mark.django_db
class TestProposeRosterSessionTracking:
    """Test the propose_roster view tracks removed dates in the session."""

    @pytest.fixture
    def airfield(self):
        """Create a default airfield for publishing."""
        return Airfield.objects.create(
            id=1,
            name="Test Field",
            identifier="TEST",
        )

    @pytest.fixture
    def rostermeister(self):
        """Create a user with rostermeister permissions."""
        user = Member.objects.create_user(
            username="rostermeister",
            email="rm@test.com",
            password="testpass123",
            first_name="Roster",
            last_name="Meister",
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )
        user.rostermeister = True
        user.save()
        user._sync_groups()
        return user

    def test_generator_without_edit_cannot_publish(self, client, rostermeister):
        from django.contrib.auth.models import Permission

        rostermeister.groups.clear()
        rostermeister.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="duty_roster", codename="can_generate_roster"
            )
        )
        client.force_login(rostermeister)
        url = reverse("duty_roster:propose_roster")
        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        session.save()
        response = client.get(url, {"year": 2026, "month": 3})
        assert response.status_code == 200
        assert b'value="publish"' not in response.content
        response = client.post(url, {"action": "publish"})
        assert response.status_code == 403

    @pytest.fixture
    def instructor_member(self):
        """Create a member eligible for instructor role."""
        return Member.objects.create(
            username="test_instructor",
            email="instructor@test.com",
            first_name="Test",
            last_name="Instructor",
            instructor=True,
            is_active=True,
            membership_status="Full Member",
            joined_club=date.today(),
        )

    def test_remove_dates_stores_in_session(
        self, client, rostermeister, instructor_member
    ):
        """Removing dates should store them in session for Roll Again."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        # First, do a GET for any initial session setup
        resp = client.get(url, {"year": 2026, "month": 3})
        assert resp.status_code == 200

        # Seed the session with a deterministic proposed roster entry
        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        session.save()
        date_to_remove = session["proposed_roster"][0]["date"]

        # POST to remove that date
        client.post(
            url,
            {
                "year": 2026,
                "month": 3,
                "action": "remove_dates",
                "remove_date": [date_to_remove],
            },
        )

        # Check session has the removed date tracked (scoped to 2026-03)
        session = client.session
        removed_key = "removed_roster_dates_2026_03"
        removed = session.get(removed_key, [])
        assert date_to_remove in removed

    def test_cancel_clears_removed_dates(self, client, rostermeister):
        """Cancelling should clear both proposed roster and removed dates."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        # First do a GET to establish the session
        client.get(url, {"year": 2026, "month": 3})

        # Set up session data
        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        removed_key = "removed_roster_dates_2026_03"
        session[removed_key] = ["2026-03-01"]
        session.save()

        # Cancel
        client.post(
            url,
            {"year": 2026, "month": 3, "action": "cancel"},
        )

        session = client.session
        assert "proposed_roster" not in session
        assert removed_key not in session

    def test_restore_dates_clears_removed_dates(self, client, rostermeister):
        """Restore All Dates should clear the removed dates list."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        # First do a GET to establish the session
        client.get(url, {"year": 2026, "month": 3})

        # Set up session data
        session = client.session
        session["proposed_roster"] = [
            {"date": "2026-03-07", "slots": {}, "diagnostics": {}}
        ]
        removed_key = "removed_roster_dates_2026_03"
        session[removed_key] = ["2026-03-01"]
        session.save()

        # Restore dates
        client.post(
            url,
            {"year": 2026, "month": 3, "action": "restore_dates"},
        )

        session = client.session
        assert removed_key not in session

    def test_roll_again_respects_removed_dates(
        self, client, rostermeister, instructor_member
    ):
        """Integration test: removed dates stay removed when clicking Roll Again (Issue #618)."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        # Generate initial roster
        resp = client.get(url, {"year": 2026, "month": 3})
        assert resp.status_code == 200

        # Verify we got a roster
        session = client.session
        proposed = session.get("proposed_roster", [])
        assert len(proposed) >= 2, (
            f"Expected at least 2 dates in proposed_roster for this test, "
            f"got {len(proposed)}. This likely indicates an issue with roster "
            "generation or operational-season configuration."
        )

        date_to_remove = proposed[0]["date"]

        # Remove one date
        client.post(
            url,
            {
                "year": 2026,
                "month": 3,
                "action": "remove_dates",
                "remove_date": [date_to_remove],
            },
        )

        # Verify date was removed
        session = client.session
        proposed_after_remove = session.get("proposed_roster", [])
        dates_after_remove = {e["date"] for e in proposed_after_remove}
        assert date_to_remove not in dates_after_remove

        # Now click "Roll Again"
        client.post(
            url,
            {"year": 2026, "month": 3, "action": "roll"},
        )

        # Verify the removed date did NOT reappear
        session = client.session
        proposed_after_roll = session.get("proposed_roster", [])
        dates_after_roll = {e["date"] for e in proposed_after_roll}
        assert (
            date_to_remove not in dates_after_roll
        ), f"Date {date_to_remove} should still be excluded after Roll Again"

    def test_roll_again_hidden_when_ortools_enabled(
        self, client, rostermeister, instructor_member
    ):
        """Roll Again button should not render when OR-Tools scheduler is enabled."""
        config = SiteConfiguration.objects.first()
        if not config:
            config = SiteConfiguration.objects.create(
                club_name="Test Club",
                domain_name="test.org",
                club_abbreviation="TC",
                schedule_instructors=True,
                schedule_tow_pilots=True,
                schedule_duty_officers=True,
                schedule_assistant_duty_officers=True,
            )
        else:
            config.schedule_instructors = True
            config.schedule_tow_pilots = True
            config.schedule_duty_officers = True
            config.schedule_assistant_duty_officers = True
        config.use_ortools_scheduler = True
        config.save()

        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [
            {"date": "2026-03-07", "slots": {}, "diagnostics": {}}
        ]
        session.save()

        response = client.post(url, {"year": 2026, "month": 3})

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        roll_again_button = re.search(
            r'<button[^>]*name="action"[^>]*value="roll"[^>]*class="[^"]*btn btn-secondary[^"]*"[^>]*>\s*🔄\s*Roll Again\s*</button>',
            content,
        )
        assert roll_again_button is None

    def test_remove_dates_visible_when_ortools_enabled(
        self, client, rostermeister, instructor_member
    ):
        """Remove Selected Dates should remain available when OR-Tools is enabled."""
        config = SiteConfiguration.objects.first()
        if not config:
            config = SiteConfiguration.objects.create(
                club_name="Test Club",
                domain_name="test.org",
                club_abbreviation="TC",
                schedule_instructors=True,
                schedule_tow_pilots=True,
                schedule_duty_officers=True,
                schedule_assistant_duty_officers=True,
            )
        else:
            config.schedule_instructors = True
            config.schedule_tow_pilots = True
            config.schedule_duty_officers = True
            config.schedule_assistant_duty_officers = True
        config.use_ortools_scheduler = True
        config.save()

        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [
            {"date": "2026-03-07", "slots": {}, "diagnostics": {}}
        ]
        session.save()

        response = client.post(url, {"year": 2026, "month": 3})

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        remove_dates_button = re.search(
            r'<button[^>]*name="action"[^>]*value="remove_dates"[^>]*class="[^"]*btn btn-warning[^"]*"[^>]*>\s*🗑️\s*Remove Selected Dates\s*</button>',
            content,
        )
        assert remove_dates_button is not None

    def test_roll_again_visible_when_ortools_disabled(
        self, client, rostermeister, instructor_member
    ):
        """Roll Again button should render when OR-Tools scheduler is disabled."""
        config = SiteConfiguration.objects.first()
        if not config:
            config = SiteConfiguration.objects.create(
                club_name="Test Club",
                domain_name="test.org",
                club_abbreviation="TC",
                schedule_instructors=True,
                schedule_tow_pilots=True,
                schedule_duty_officers=True,
                schedule_assistant_duty_officers=True,
            )
        else:
            config.schedule_instructors = True
            config.schedule_tow_pilots = True
            config.schedule_duty_officers = True
            config.schedule_assistant_duty_officers = True
        config.use_ortools_scheduler = False
        config.save()

        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [
            {"date": "2026-03-07", "slots": {}, "diagnostics": {}}
        ]
        session.save()

        response = client.post(url, {"year": 2026, "month": 3})

        assert response.status_code == 200
        content = response.content.decode("utf-8")
        roll_again_button = re.search(
            r'<button[^>]*name="action"[^>]*value="roll"[^>]*class="[^"]*btn btn-secondary[^"]*"[^>]*>\s*🔄\s*Roll Again\s*</button>',
            content,
        )
        assert roll_again_button is not None

    def test_publish_clears_removed_dates(self, client, rostermeister, airfield):
        """Publishing roster should clear both proposed roster and removed dates."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        # First do a GET to establish the session
        client.get(url, {"year": 2026, "month": 3})

        # Set up session data
        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        removed_key = "removed_roster_dates_2026_03"
        session[removed_key] = ["2026-03-01"]
        session.save()

        # Publish (this will redirect)
        response = client.post(
            url,
            {"year": 2026, "month": 3, "action": "publish"},
        )

        # Verify redirect
        assert response.status_code == 302

        # Verify session was cleaned up
        session = client.session
        assert "proposed_roster" not in session
        assert removed_key not in session

    def test_explicit_range_is_reflected_in_context(
        self, client, rostermeister, instructor_member
    ):
        """Providing start/end dates should be reflected in template context."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        response = client.get(
            url,
            {
                "start_date": "2026-03-15",
                "end_date": "2026-05-02",
            },
        )

        assert response.status_code == 200
        assert response.context["start_date"] == date(2026, 3, 15)
        assert response.context["end_date"] == date(2026, 5, 2)
        assert response.context["month_span"] == 3

    def test_remove_dates_stores_in_range_session_key(
        self, client, rostermeister, instructor_member
    ):
        """Removing dates in a custom range should use range-scoped session key."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        response = client.get(
            url,
            {
                "start_date": "2026-03-15",
                "end_date": "2026-05-02",
            },
        )
        assert response.status_code == 200

        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-15", "slots": {}}]
        session.save()

        client.post(
            url,
            {
                "start_date": "2026-03-15",
                "end_date": "2026-05-02",
                "action": "remove_dates",
                "remove_date": ["2026-03-15"],
            },
        )

        session = client.session
        removed_key = "removed_roster_dates_2026-03-15_2026-05-02"
        removed = session.get(removed_key, [])
        assert "2026-03-15" in removed

    def test_invalid_reversed_range_shows_error_and_falls_back(
        self, client, rostermeister, instructor_member
    ):
        """Reversed range should show an error and fall back to default month range."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        response = client.get(
            url,
            {
                "start_date": "2026-05-02",
                "end_date": "2026-03-15",
            },
        )

        assert response.status_code == 200

        messages = list(response.context["messages"])
        assert any("Invalid roster date range." in str(m) for m in messages)

        # Ensure fallback produced a valid range and did not retain reversed values.
        assert response.context["start_date"] <= response.context["end_date"]
        assert response.context["start_date"] != date(2026, 5, 2)

    def test_cross_year_range_omits_single_year_season_summary(
        self, client, rostermeister, instructor_member
    ):
        """Cross-year ranges should not expose misleading single-year season bounds."""
        SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.example.com",
            club_abbreviation="TC",
            schedule_instructors=True,
        )

        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        response = client.get(
            url,
            {
                "start_date": "2026-12-20",
                "end_date": "2027-01-10",
            },
        )

        assert response.status_code == 200
        operational_info = response.context["operational_info"]
        assert operational_info.get("range_spans_years") is True
        assert "season_start" not in operational_info
        assert "season_end" not in operational_info

    def test_slot_eligibility_uses_selected_range_month_span(
        self, client, rostermeister, instructor_member
    ):
        """Eligibility caps should use selected start/end range, not only draft min/max."""
        DutyPreference.objects.update_or_create(
            member=instructor_member,
            defaults={"max_assignments_per_month": 1},
        )

        client.login(username="rostermeister", password="testpass123")
        session = client.session
        session["proposed_roster"] = [
            {
                "date": "2026-04-04",
                "slots": {"instructor": instructor_member.id},
            },
            {
                "date": "2026-04-05",
                "slots": {"instructor": None},
            },
        ]
        session.save()

        response = client.post(
            reverse("duty_roster:get_eligible_members_for_slot"),
            {
                "date": "2026-04-05",
                "role": "instructor",
                "current_member_id": "",
                "start_date": "2026-03-31",
                "end_date": "2026-05-01",
            },
        )

        assert response.status_code == 200
        payload = response.json()
        member_row = next(
            m for m in payload["eligible_members"] if m["id"] == instructor_member.id
        )

        # Range spans Mar/Apr/May -> 3 months, so cap should be 3 for monthly rate 1.
        assert member_row["max_assignments"] == 3
        assert member_row["warnings"]["at_max"] is False

    def test_slot_eligibility_handles_malformed_draft_dates(
        self, client, rostermeister, instructor_member
    ):
        """Malformed draft dates should not cause eligible-member endpoint failures."""
        client.login(username="rostermeister", password="testpass123")
        session = client.session
        session["proposed_roster"] = [
            {"date": "not-a-date", "slots": {"instructor": None}},
            {"date": "2026-04-05", "slots": {"instructor": instructor_member.id}},
        ]
        session.save()

        response = client.post(
            reverse("duty_roster:get_eligible_members_for_slot"),
            {
                "date": "2026-04-05",
                "role": "instructor",
                "current_member_id": "",
            },
        )

        assert response.status_code == 200
        payload = response.json()
        assert "eligible_members" in payload

    def test_publish_uses_draft_range_when_posted_range_differs(
        self, client, rostermeister, airfield
    ):
        """Publish should use the draft/session range, not edited POST range fields."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        DutyAssignment.objects.create(date=date(2026, 3, 7), location=airfield)

        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "action": "publish",
            },
            follow=True,
        )

        assert response.status_code == 200
        messages = [str(m) for m in response.context["messages"]]
        assert any(
            "Duty roster published for 2026-03-01 to 2026-03-31" in m for m in messages
        )

    def test_publish_redirects_to_effective_draft_month(
        self, client, rostermeister, airfield
    ):
        """Publish should redirect to the month of the effective draft range."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "action": "publish",
            },
        )

        assert response.status_code == 302
        expected = reverse(
            "duty_roster:duty_calendar_month", kwargs={"year": 2026, "month": 3}
        )
        assert response["Location"].endswith(expected)

    def test_publish_clears_stale_assignments_across_effective_range(
        self, client, rostermeister, airfield
    ):
        """Publish should clear stale assignments for omitted dates in draft range."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        DutyAssignment.objects.create(date=date(2026, 3, 7), location=airfield)
        DutyAssignment.objects.create(date=date(2026, 3, 14), location=airfield)

        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-07", "slots": {}}]
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "action": "publish",
            },
            follow=True,
        )

        assert response.status_code == 200
        assert DutyAssignment.objects.filter(date=date(2026, 3, 7)).exists()
        assert not DutyAssignment.objects.filter(date=date(2026, 3, 14)).exists()

    def test_rejects_proposal_ranges_longer_than_max(self, client, rostermeister):
        """Very large explicit date ranges should be rejected with a clear message."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        response = client.get(
            url,
            {
                "start_date": "2026-01-01",
                "end_date": "2027-06-01",
            },
        )

        assert response.status_code == 200
        messages = [str(m) for m in response.context["messages"]]
        assert any("cannot exceed 12 months" in m for m in messages)

    def test_publish_skips_invalid_draft_entries(self, client, rostermeister, airfield):
        """Malformed draft dates should be skipped instead of aborting publish."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [
            {"date": "not-a-date", "slots": {}},
            {"date": "2026-03-08", "slots": {}},
        ]
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "year": 2026,
                "month": 3,
                "action": "publish",
            },
            follow=True,
        )

        assert response.status_code == 200
        assert DutyAssignment.objects.filter(date=date(2026, 3, 8)).exists()

    def test_remove_dates_renders_effective_draft_range(
        self, client, rostermeister, instructor_member
    ):
        """Non-roll actions should render the persisted draft range back to the form."""
        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")

        session = client.session
        session["proposed_roster"] = [{"date": "2026-03-15", "slots": {}}]
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "start_date": "2026-04-01",
                "end_date": "2026-04-30",
                "action": "remove_dates",
                "remove_date": ["2026-03-15"],
            },
        )

        assert response.status_code == 200
        assert response.context["start_date"] == date(2026, 3, 1)
        assert response.context["end_date"] == date(2026, 3, 31)
        assert response.context["month_span"] == 1

    def test_publish_without_airfield_shows_friendly_error(
        self, client, rostermeister, instructor_member
    ):
        """
        Publishing when no active airfield exists should not crash with
        DoesNotExist; it should show a friendly error AND preserve the saved
        draft + date range (not regenerate them).

        (Regression test for the dev-environment bug where
        ``Airfield.objects.get(pk=1)`` raised ``DoesNotExist`` on a fresh DB,
        plus the PR #1121 review finding that the failed-publish redirect to a
        GET regenerated the draft and clobbered manual edits.)
        """
        # Ensure no airfields exist at all.
        Airfield.objects.all().delete()

        client.login(username="rostermeister", password="testpass123")
        url = reverse("duty_roster:propose_roster")
        client.get(url, {"year": 2026, "month": 3})

        # Establish a saved draft with a manual edit (instructor assigned) and
        # an explicit March 2026 date range (NOT the current month).
        manual_draft = [
            {"date": "2026-03-07", "slots": {"instructor": str(instructor_member.pk)}},
            {"date": "2026-03-14", "slots": {}},
        ]
        session = client.session
        session["proposed_roster"] = manual_draft
        session["proposed_roster_range"] = {
            "start_date": "2026-03-01",
            "end_date": "2026-03-31",
        }
        session.save()

        response = client.post(
            url,
            {
                "year": 2026,
                "month": 3,
                "start_date": "2026-03-01",
                "end_date": "2026-03-31",
                "action": "publish",
            },
        )

        # The failed POST should render the draft (200), not redirect (302).
        assert response.status_code == 200
        # A friendly error message is shown (not a 500).
        assert b"airfield" in response.content.lower()

        # The saved draft must be preserved — same dates and the manual edit.
        session = client.session
        assert session.get("proposed_roster") == manual_draft

        # The rendered draft must match what was saved (manual edit intact).
        rendered_dates = [e["date"].isoformat() for e in response.context["draft"]]
        assert "2026-03-07" in rendered_dates
        assert "2026-03-14" in rendered_dates
        instructor_row = next(
            e
            for e in response.context["draft"]
            if e["date"].isoformat() == "2026-03-07"
        )
        assert str(instructor_member.pk) in instructor_row["slots"].values()

        # The date range must not have switched to the current month.
        assert response.context["start_date"] == date(2026, 3, 1)
        assert response.context["end_date"] == date(2026, 3, 31)
