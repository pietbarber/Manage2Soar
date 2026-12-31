"""Tests for DutyRosterMessage feature (Issue #551).

This module tests the rich HTML roster message functionality that replaces
the plain-text duty_roster_announcement field in SiteConfiguration.
"""

import pytest
from django.contrib.auth.models import Group
from django.urls import reverse

from duty_roster.forms import DutyRosterMessageForm
from duty_roster.models import DutyRosterMessage
from members.models import Member
from siteconfig.models import MembershipStatus, SiteConfiguration


@pytest.fixture
def membership_statuses(db):
    """Create necessary membership statuses."""
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True, "sort_order": 10}
    )


@pytest.fixture
def siteconfig(db):
    """Get or create SiteConfiguration for testing."""
    config, _ = SiteConfiguration.objects.get_or_create(
        defaults={
            "club_name": "Test Club",
            "domain_name": "test.org",
            "club_abbreviation": "TC",
        }
    )
    return config


@pytest.fixture
def rostermeister(db, membership_statuses, siteconfig):
    """Create a rostermeister user."""
    user = Member.objects.create_user(
        username="rostermeister",
        email="rostermeister@test.org",
        password="testpass123",
        first_name="Roster",
        last_name="Meister",
        membership_status="Full Member",
        rostermeister=True,
    )
    user.groups.add(Group.objects.get(name="Rostermeisters"))
    return user


@pytest.fixture
def regular_member(db, membership_statuses, siteconfig):
    """Create a regular member without rostermeister privileges."""
    user = Member.objects.create_user(
        username="regular",
        email="regular@test.org",
        password="testpass123",
        first_name="Regular",
        last_name="Member",
        membership_status="Full Member",
        rostermeister=False,
    )
    return user


@pytest.fixture
def roster_message(db):
    """Create a DutyRosterMessage instance."""
    # Use get_or_create for singleton pattern (consistent with model's classmethod)
    message, created = DutyRosterMessage.objects.get_or_create(
        id=1,
        defaults={
            "content": "<p>Test announcement with <strong>HTML</strong> content.</p>",
            "is_active": True,
        },
    )
    return message


@pytest.mark.django_db
class TestDutyRosterMessageModel:
    """Tests for the DutyRosterMessage model."""

    def test_create_message(self, db):
        """Test creating a DutyRosterMessage instance."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "<p>Hello World</p>"
        message.is_active = True
        message.save()
        assert message.pk is not None
        assert message.content == "<p>Hello World</p>"
        assert message.is_active is True

    def test_singleton_pattern(self, db):
        """Test that only one DutyRosterMessage can exist (singleton)."""
        from django.core.exceptions import ValidationError

        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "<p>First</p>"
        message.save()

        # Trying to create a second instance should raise ValidationError from model.clean()
        # The model's save() calls full_clean() which calls clean(), raising ValidationError
        # before the database CheckConstraint is evaluated
        with pytest.raises(ValidationError, match="Only one Duty Roster Message"):
            msg = DutyRosterMessage(id=2, content="<p>Second</p>")
            msg.save()

        # Should still only have one instance
        assert DutyRosterMessage.objects.count() == 1
        # The first one should still exist
        message = DutyRosterMessage.objects.first()
        assert message is not None
        assert message.content == "<p>First</p>"

    def test_get_message_returns_active_message(self, roster_message):
        """Test get_message() returns the active message."""
        message = DutyRosterMessage.get_message()
        assert message is not None
        assert message.pk == roster_message.pk

    def test_get_message_returns_none_when_inactive(self, db):
        """Test get_message() returns None when message is inactive."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "<p>Inactive message</p>"
        message.is_active = False
        message.save()
        assert DutyRosterMessage.get_message() is None

    def test_get_message_returns_none_when_empty(self, db):
        """Test get_message() returns None when content is empty."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = ""
        message.is_active = True
        message.save()
        assert DutyRosterMessage.get_message() is None

    def test_get_message_returns_none_when_whitespace_only(self, db):
        """Test get_message() returns None when content is whitespace only."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "   \n\t  "
        message.is_active = True
        message.save()
        assert DutyRosterMessage.get_message() is None

    def test_get_or_create_message_creates_if_not_exists(self, db):
        """Test get_or_create_message() creates a message if none exists."""
        DutyRosterMessage.objects.all().delete()
        assert DutyRosterMessage.objects.count() == 0

        message = DutyRosterMessage.get_or_create_message()
        assert message is not None
        assert DutyRosterMessage.objects.count() == 1

    def test_get_or_create_message_returns_existing(self, roster_message):
        """Test get_or_create_message() returns existing message."""
        message = DutyRosterMessage.get_or_create_message()
        assert message.pk == roster_message.pk

    def test_str_representation(self, roster_message):
        """Test string representation of DutyRosterMessage."""
        str_repr = str(roster_message)
        assert "Rostermeister Message" in str_repr

    def test_str_representation_empty(self, db):
        """Test string representation when content is empty."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = ""
        message.save()
        assert "empty" in str(message).lower()

    def test_updated_by_tracking(self, roster_message, rostermeister):
        """Test that updated_by field can be set."""
        roster_message.updated_by = rostermeister
        roster_message.save()
        roster_message.refresh_from_db()
        assert roster_message.updated_by == rostermeister

    def test_sanitizes_script_tags(self, db):
        """Test that script tags are sanitized on save (XSS prevention)."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "<p>Safe content</p><script>alert('XSS')</script>"
        message.is_active = True
        message.save()
        message.refresh_from_db()
        # Script tag should be stripped (content remains as plain text)
        assert "<script>" not in message.content
        assert "</script>" not in message.content
        # Safe content should remain
        assert "<p>Safe content</p>" in message.content

    def test_sanitizes_event_handlers(self, db):
        """Test that event handlers are sanitized (XSS prevention)."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = '<p onclick="alert(1)">Click me</p>'
        message.is_active = True
        message.save()
        message.refresh_from_db()
        # Event handler should be stripped
        assert "onclick" not in message.content
        assert "alert" not in message.content
        # Safe content should remain
        assert "<p>Click me</p>" in message.content

    def test_sanitizes_iframe_tags(self, db):
        """Test that iframe tags are sanitized (XSS prevention)."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = '<p>Safe</p><iframe src="evil.com"></iframe>'
        message.is_active = True
        message.save()
        message.refresh_from_db()
        # Iframe should be stripped
        assert "<iframe" not in message.content
        assert "evil.com" not in message.content
        # Safe content should remain
        assert "<p>Safe</p>" in message.content

    def test_preserves_safe_html(self, db):
        """Test that safe HTML formatting is preserved."""
        DutyRosterMessage.objects.all().delete()
        safe_html = (
            "<p><strong>Bold</strong> and <em>italic</em> text</p>"
            "<ul><li>Item 1</li><li>Item 2</li></ul>"
            '<a href="https://example.com" title="Link">Link text</a>'
        )
        message = DutyRosterMessage.get_or_create_message()
        message.content = safe_html
        message.is_active = True
        message.save()
        message.refresh_from_db()
        # All safe tags should be preserved
        assert "<strong>Bold</strong>" in message.content
        assert "<em>italic</em>" in message.content
        assert "<ul>" in message.content
        assert "<li>Item 1</li>" in message.content
        assert '<a href="https://example.com"' in message.content


@pytest.mark.django_db
class TestDutyRosterMessageForm:
    """Tests for the DutyRosterMessageForm."""

    def test_form_valid_with_content(self):
        """Test form is valid with content."""
        form = DutyRosterMessageForm(
            data={
                "content": "<p>Test message</p>",
                "is_active": True,
            }
        )
        assert form.is_valid()

    def test_form_valid_with_empty_content(self):
        """Test form is valid with empty content (to clear message)."""
        form = DutyRosterMessageForm(
            data={
                "content": "",
                "is_active": True,
            }
        )
        assert form.is_valid()

    def test_form_valid_when_inactive(self):
        """Test form is valid when is_active is False."""
        form = DutyRosterMessageForm(
            data={
                "content": "<p>Some content</p>",
                "is_active": False,
            }
        )
        assert form.is_valid()


@pytest.mark.django_db
class TestEditRosterMessageView:
    """Tests for the edit_roster_message view."""

    def test_view_requires_login(self, client):
        """Test that the view requires authentication."""
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 302
        assert "/login/" in response.url

    def test_regular_member_denied(self, client, regular_member):
        """Test that regular members cannot access the view."""
        client.force_login(regular_member)
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 302  # Redirects to login

    def test_rostermeister_can_access(self, client, rostermeister):
        """Test that rostermeisters can access the view."""
        client.force_login(rostermeister)
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 200
        assert b"Edit Roster Announcement" in response.content

    def test_staff_without_message_permission_is_denied(
        self, client, membership_statuses, siteconfig
    ):
        """Staff status alone does not grant roster message access."""
        staff_user = Member.objects.create_user(
            username="staff",
            email="staff@test.org",
            password="testpass123",
            first_name="Staff",
            last_name="User",
            membership_status="Full Member",
            is_staff=True,
        )
        client.force_login(staff_user)
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 302
        assert "login" in response.url

    def test_explicit_legacy_permission_can_access(self, client, membership_statuses):
        user = Member.objects.create_user(
            username="legacy-message-grant", membership_status="Full Member"
        )
        from django.contrib.auth.models import Permission

        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="duty_roster",
                codename="edit_dutyroster_message",
            )
        )
        client.force_login(user)
        response = client.get(reverse("duty_roster:edit_roster_message"))
        assert response.status_code == 200

    def test_rostermeister_has_message_permission(self, rostermeister):
        assert rostermeister.has_perm("duty_roster.edit_dutyroster_message")

    def test_superuser_can_access(self, client, membership_statuses, siteconfig):
        """Test that superusers can access the view."""
        superuser = Member.objects.create_superuser(
            username="superuser",
            email="superuser@test.org",
            password="testpass123",
            first_name="Super",
            last_name="User",
            membership_status="Full Member",
        )
        client.force_login(superuser)
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 200
        assert b"Edit Roster Announcement" in response.content

    def test_view_displays_form(self, client, rostermeister):
        """Test that the view displays the form."""
        client.force_login(rostermeister)
        url = reverse("duty_roster:edit_roster_message")
        response = client.get(url)
        assert response.status_code == 200
        assert b"form" in response.content
        assert b"Save Message" in response.content

    def test_view_creates_message_on_first_access(self, client, rostermeister, db):
        """Test that accessing the view creates a message if none exists."""
        DutyRosterMessage.objects.all().delete()
        assert DutyRosterMessage.objects.count() == 0

        client.force_login(rostermeister)
        url = reverse("duty_roster:edit_roster_message")
        client.get(url)

        assert DutyRosterMessage.objects.count() == 1

    def test_save_message(self, client, rostermeister, db):
        """Test saving a message."""
        DutyRosterMessage.objects.all().delete()
        client.force_login(rostermeister)
        url = reverse("duty_roster:edit_roster_message")

        response = client.post(
            url,
            {
                "content": "<p>New announcement!</p>",
                "is_active": True,
            },
        )

        assert response.status_code == 302  # Redirects to calendar
        message = DutyRosterMessage.objects.first()
        assert message is not None
        assert "<p>New announcement!</p>" in message.content
        assert message.is_active is True
        assert message.updated_by == rostermeister

    def test_update_existing_message(self, client, rostermeister, roster_message):
        """Test updating an existing message."""
        client.force_login(rostermeister)
        url = reverse("duty_roster:edit_roster_message")

        response = client.post(
            url,
            {
                "content": "<p>Updated content!</p>",
                "is_active": False,
            },
        )

        assert response.status_code == 302
        roster_message.refresh_from_db()
        assert "<p>Updated content!</p>" in roster_message.content
        assert roster_message.is_active is False


@pytest.mark.django_db
class TestCalendarDisplaysRosterMessage:
    """Tests for calendar view displaying the roster message."""

    def test_calendar_displays_message(self, client, regular_member, roster_message):
        """Test that the calendar displays the active message."""
        client.force_login(regular_member)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        assert b"bi-megaphone" in response.content
        assert b"Roster Manager Announcement" in response.content
        assert b"HTML" in response.content  # From the <strong>HTML</strong> in fixture

    def test_calendar_no_message_when_inactive(self, client, regular_member, db):
        """Test that the calendar doesn't display inactive messages."""
        DutyRosterMessage.objects.all().delete()
        message = DutyRosterMessage.get_or_create_message()
        message.content = "<p>Hidden message</p>"
        message.is_active = False
        message.save()

        client.force_login(regular_member)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        assert b"Hidden message" not in response.content

    def test_calendar_no_message_when_empty(self, client, regular_member, db):
        """Test that the calendar doesn't display empty messages."""
        DutyRosterMessage.objects.all().delete()

        client.force_login(regular_member)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        # Regular member shouldn't see the "Add Announcement" button
        assert b"Add Announcement" not in response.content

    def test_rostermeister_sees_edit_button(
        self, client, rostermeister, roster_message
    ):
        """Test that rostermeisters see the edit button."""
        client.force_login(rostermeister)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        assert b"bi-pencil" in response.content  # Edit icon
        assert (
            b"edit_roster_message" in response.content
            or b"message/edit" in response.content
        )

    def test_rostermeister_sees_add_button_when_no_message(
        self, client, rostermeister, db
    ):
        """Test that rostermeisters see 'Add Announcement' when no message exists."""
        DutyRosterMessage.objects.all().delete()

        client.force_login(rostermeister)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        assert b"Add Announcement" in response.content

    def test_regular_member_no_edit_button(
        self, client, regular_member, roster_message
    ):
        """Test that regular members don't see the edit button."""
        client.force_login(regular_member)
        url = reverse("duty_roster:duty_calendar")
        response = client.get(url)

        assert response.status_code == 200
        assert b"bi-pencil" not in response.content


@pytest.mark.django_db
class TestTemplateTag:
    """Tests for the get_roster_message template tag."""

    def test_template_tag_returns_active_message(self, roster_message):
        """Test that the template tag returns the active message."""
        from duty_roster.templatetags.duty_extras import get_roster_message

        message = get_roster_message()
        assert message is not None
        assert message.pk == roster_message.pk

    def test_template_tag_returns_none_when_no_message(self, db):
        """Test that the template tag returns None when no message exists."""
        from duty_roster.templatetags.duty_extras import get_roster_message

        DutyRosterMessage.objects.all().delete()
        message = get_roster_message()
        assert message is None
