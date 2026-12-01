"""Browser coverage for privileged profile contact reveals."""

import re

from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from playwright.sync_api import expect

from siteconfig.models import SiteConfiguration

from .conftest import DjangoPlaywrightTestCase


class TestMemberContactPrivacyRevealE2E(DjangoPlaywrightTestCase):
    def setUp(self):
        super().setUp()
        SiteConfiguration.objects.all().delete()
        SiteConfiguration.objects.create(
            club_name="Test Club",
            domain_name="test.org",
            club_abbreviation="TC",
        )
        self.viewer = self.create_test_member(username="privacy_staff", is_staff=True)
        # The roles-permissions refactor moved privileged contact reveal from
        # bare staff status to the ``view_privileged_contact`` permission
        # (see is_privileged_viewer / migration 0043). Ensure the permission
        # exists and grant it directly to the viewer: the live-server e2e suite
        # flushes its committed database between tests, so the data-migration
        # row that 0043 creates may already be gone by the time this test runs
        # (unlike a ``Meta.permissions`` entry such as ``access_safety_reports``,
        # which Django re-creates). ``get_or_create`` mirrors 0043's own
        # creation so the grant is self-sufficient regardless of e2e ordering.
        content_type = ContentType.objects.get(app_label="members", model="member")
        permission, _ = Permission.objects.get_or_create(
            content_type=content_type,
            codename="view_privileged_contact",
            defaults={"name": "Can view privileged member contact details"},
        )
        self.viewer.user_permissions.add(permission)
        self.subject = self.create_test_member(
            username="privacy_subject",
            email="private@example.com",
            phone="6615550100",
            address="1 Private Way",
            city="Lancaster",
            state_code="CA",
            zip_code="93534",
            contact_visibility={"email": "hide", "phone": "hide", "address": "hide"},
        )

    def test_privileged_contact_reveals_are_hidden_until_activated(self):
        self.login(username=self.viewer.username)
        self.page.goto(f"{self.live_server_url}/members/{self.subject.pk}/view/")

        redaction_modal = self.page.locator("#redaction-alert-modal")
        redaction_modal.wait_for(state="visible")
        assert (
            "Click a Redacted field to reveal it temporarily."
            in redaction_modal.inner_text()
        )
        redaction_modal.get_by_role("button", name="Dismiss").click()
        redaction_modal.wait_for(state="hidden")

        reveals = self.page.locator(".staff-reveal")
        expect(reveals).to_have_count(3)
        for index in range(3):
            expect(reveals.nth(index).locator(".staff-revealed")).not_to_be_visible()

        # The reveal handlers toggle a class synchronously, but Playwright only
        # guarantees the input event was dispatched — not that the DOM update
        # landed before the next line runs. Auto-waiting assertions keep this
        # from losing the race when the event loop is slow under full-suite load.
        reveals.nth(0).click()
        expect(reveals.nth(0)).to_have_class(re.compile(r"is-revealed"))
        expect(reveals.nth(0).locator(".staff-revealed")).to_be_visible()

        phone_reveal = reveals.nth(1)
        phone_reveal.focus()
        self.page.keyboard.press("Enter")
        expect(phone_reveal).to_have_class(re.compile(r"is-revealed"))
        expect(phone_reveal.locator(".staff-revealed")).to_be_visible()

        address_reveal = reveals.nth(2)
        address_reveal.focus()
        self.page.keyboard.press("Space")
        expect(address_reveal).to_have_class(re.compile(r"is-revealed"))
        expect(address_reveal.locator(".staff-revealed")).to_be_visible()
