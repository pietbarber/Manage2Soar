"""E2E coverage for member list filter UI interactions.

Validates browser behavior for the accordion-based filter controls:
- accordion opens and exposes filter controls
- role checkbox interaction filters visible members
- Clear Statuses unchecks status filters and Apply Filters shows empty state
- live search updates the member count label (0/1/N matches, restore on clear)
- paginated directories show the page-local match count
"""

from e2e_tests.e2e.conftest import DjangoPlaywrightTestCase
from members.models import Member
from members.utils.membership import clear_active_membership_statuses_cache
from siteconfig.models import MembershipStatus


class TestMemberListFilters(DjangoPlaywrightTestCase):
    def setUp(self):
        super().setUp()

        MembershipStatus.objects.get_or_create(
            name="Aero Member", defaults={"is_active": True, "sort_order": 10}
        )
        MembershipStatus.objects.get_or_create(
            name="Guest Pilot", defaults={"is_active": False, "sort_order": 20}
        )
        clear_active_membership_statuses_cache()

    def test_member_list_filter_accordion_role_and_clear_statuses_flow(self):
        self.create_test_member(
            username="memberviewer",
            first_name="View",
            last_name="User",
            membership_status="Aero Member",
        )
        self.create_test_member(
            username="manageractive",
            first_name="Manager",
            last_name="Active",
            membership_status="Aero Member",
            member_manager=True,
        )
        self.create_test_member(
            username="regularactive",
            first_name="Regular",
            last_name="Active",
            membership_status="Aero Member",
            member_manager=False,
        )
        self.create_test_member(
            username="guestinactive",
            first_name="Guest",
            last_name="Inactive",
            membership_status="Guest Pilot",
            member_manager=True,
        )

        self.login(username="memberviewer")
        self.page.goto(f"{self.live_server_url}/members/")

        # Default view: active members shown, inactive hidden.
        assert self.page.locator("text=Manager Active").first.is_visible()
        assert self.page.locator("text=Regular Active").first.is_visible()
        assert self.page.locator("text=Guest Inactive").count() == 0

        # Open accordion and apply role filter through the form.
        self.page.click('button[data-bs-target="#memberFiltersCollapse"]')
        self.page.wait_for_selector("#memberFiltersCollapse.show")
        self.page.check('input[name="role"][value="member_manager"]')
        self.page.click('#filterForm button[type="submit"]')
        self.page.wait_for_url(f"{self.live_server_url}/members/**")

        assert self.page.locator("text=Manager Active").first.is_visible()
        assert self.page.locator("text=Regular Active").count() == 0

        # Reset and verify clear-statuses + apply-filters browser behavior.
        self.page.goto(f"{self.live_server_url}/members/")
        self.page.click('button[data-bs-target="#memberFiltersCollapse"]')
        self.page.wait_for_selector("#memberFiltersCollapse.show")

        checked_before = self.page.locator('input[name="status"]:checked').count()
        assert checked_before > 0

        self.page.click("#clearStatusFilters")
        checked_after = self.page.locator('input[name="status"]:checked').count()
        assert checked_after == 0

        self.page.click('#filterForm button[type="submit"]')
        self.page.wait_for_url(f"{self.live_server_url}/members/**")
        assert self.page.locator("text=No members found").first.is_visible()

    def _search_and_get_count_label(self, term):
        """Type into the live search box and return the member count label."""
        self.page.fill("#memberSearch", term)
        # The input event handler updates the label synchronously; reading the
        # text content afterwards is enough to observe the new value.
        return (self.page.text_content("#memberCount") or "").strip()

    def test_member_list_live_search_count_label_branches(self):
        """Live search rewrites the count label for 0/1/N matches and restores it on clear."""
        self.create_test_member(
            username="countviewer",
            first_name="Count",
            last_name="Viewer",
            membership_status="Aero Member",
        )
        self.create_test_member(
            username="alphasrch",
            first_name="Alpha",
            last_name="Searchable",
            membership_status="Aero Member",
        )
        self.create_test_member(
            username="betasrch",
            first_name="Beta",
            last_name="Searchable",
            membership_status="Aero Member",
        )
        self.create_test_member(
            username="gammaunr",
            first_name="Gamma",
            last_name="Unrelated",
            membership_status="Aero Member",
        )

        self.login(username="countviewer")
        self.page.goto(f"{self.live_server_url}/members/")

        # Small directory: not paginated, so the label starts as the plain total.
        initial_label = (self.page.text_content("#memberCount") or "").strip()
        assert initial_label == "(4 members)"

        # Plural matches.
        assert self._search_and_get_count_label("searchable") == "(2 members)"
        # Singular match.
        assert self._search_and_get_count_label("alpha") == "(1 member)"
        # Zero matches.
        assert self._search_and_get_count_label("zzznope") == "(0 members)"
        # Clearing the search restores the original total label.
        assert self._search_and_get_count_label("") == initial_label

    def test_member_list_live_search_paginated_page_local_count(self):
        """Paginated directories append the page-local match count to the label."""
        self.create_test_member(
            username="bigviewer",
            first_name="Big",
            last_name="Viewer",
            membership_status="Aero Member",
        )
        self.create_test_member(
            username="pageonesrch",
            first_name="Page",
            last_name="Aardvark",
            membership_status="Aero Member",
        )
        # 150 bulk members pushes the directory past the 150-per-page limit.
        # "Aardvark" sorts before "Member..." so the searchable member lands on page 1.
        Member.objects.bulk_create(
            [
                Member(
                    username=f"bulkmember{i:03d}",
                    first_name="Bulk",
                    last_name=f"Member{i:03d}",
                    email=f"bulkmember{i:03d}@example.com",
                    membership_status="Aero Member",
                    password="!",
                )
                for i in range(150)
            ]
        )

        self.login(username="bigviewer")
        self.page.goto(f"{self.live_server_url}/members/")

        # 152 members -> paginated, and the pagination nav is rendered.
        initial_label = (self.page.text_content("#memberCount") or "").strip()
        assert initial_label == "(152 members)"
        assert self.page.locator(
            'nav[aria-label="Member list pagination"]'
        ).is_visible()
        assert self.page.get_attribute("#memberCount", "data-paginated") == "true"

        # Match on page 1: label keeps the total and appends the page-local count.
        assert (
            self._search_and_get_count_label("aardvark")
            == "(152 members) · 1 on this page"
        )
        # Match that only exists on page 2: page 1 shows zero local matches.
        assert (
            self._search_and_get_count_label("viewer")
            == "(152 members) · 0 on this page"
        )
