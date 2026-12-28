import pytest
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from cms.models import HomePageContent, Page
from siteconfig.models import SiteConfiguration


@pytest.mark.django_db
def test_anonymous_navbar_shows_resources_drawer(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )

    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Resources" in response.content
    assert b"Document Root" in response.content
    assert b"Report Website Issue" not in response.content


@pytest.mark.django_db
def test_anonymous_navbar_is_simplified(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )

    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Duty Roster" in response.content
    assert b"Training Syllabus" in response.content
    assert b"Contact Us" in response.content
    assert b"Membership Application" in response.content
    assert b'id="membersDropdown"' not in response.content
    assert b'id="logsheetDropdown"' not in response.content
    assert b'id="equipmentDropdown"' not in response.content
    assert b'id="instructorDropdown"' not in response.content
    assert b'id="clubFinancesDropdown"' not in response.content


@pytest.mark.django_db
def test_member_navbar_shows_report_issue_and_no_welcome_prefix(
    client, django_user_model
):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    user = django_user_model.objects.create_user(
        username="navmember",
        password="testpass123",
        membership_status="Full Member",
        first_name="Nav",
        last_name="Member",
    )

    client.login(username="navmember", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Resources" in response.content
    assert b"Report Website Issue" in response.content
    assert b"Welcome," not in response.content


@pytest.mark.django_db
def test_resources_drawer_lists_promoted_page(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    Page.objects.create(
        title="Operations",
        slug="operations",
        is_public=True,
        promote_to_navbar=True,
        navbar_title="Operations Docs",
        navbar_rank=2,
    )

    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Operations Docs" in response.content


@pytest.mark.django_db
def test_member_navbar_resources_includes_footer_links(client, django_user_model):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": '<p><a href="https://example.com/weather">Weather</a></p>',
        },
    )
    user = django_user_model.objects.create_user(
        username="memberfooter",
        password="testpass123",
        membership_status="Full Member",
    )

    client.login(username="memberfooter", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Weather" in response.content


@pytest.mark.django_db
def test_member_home_renders_without_footer_content(client, django_user_model):
    # This test requires the member footer to be absent; the seed
    # migration (0022) creates one, so remove it first.
    HomePageContent.objects.filter(slug="footer").delete()
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    user = django_user_model.objects.create_user(
        username="membernofooter",
        password="testpass123",
        membership_status="Full Member",
    )

    client.login(username="membernofooter", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200


@pytest.mark.django_db
def test_safety_officer_links_are_in_resources_not_top_level_safety(
    client, django_user_model
):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    user = django_user_model.objects.create_user(
        username="safetymenu",
        password="testpass123",
        membership_status="Full Member",
    )
    user.safety_officer = True
    user.save()
    # The navbar gates the safety links on the registered capability, not the
    # legacy safety_officer flag, so grant the permission explicitly (the user
    # is created after the legacy-mapping migration has already run).
    user.user_permissions.add(
        Permission.objects.get(
            content_type=ContentType.objects.get(
                app_label="members", model="safetyreport"
            ),
            codename="access_safety_reports",
        )
    )

    client.login(username="safetymenu", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Safety Dashboard" in response.content
    assert b"Suggestion Box Reports" in response.content
    assert b'id="safetyDropdown"' not in response.content


@pytest.mark.django_db
def test_logsheet_drawer_shows_commercial_ticket_link_for_duty_officer_when_enabled(
    client, django_user_model
):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        commercial_rides_enabled=True,
    )
    user = django_user_model.objects.create_user(
        username="donav",
        password="testpass123",
        membership_status="Full Member",
        duty_officer=True,
    )

    user._sync_groups()
    client.login(username="donav", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Commercial Ticket Register" in response.content
    assert b"Issue Commercial Ticket" in response.content


@pytest.mark.django_db
def test_logsheet_drawer_hides_commercial_ticket_link_when_feature_disabled(
    client, django_user_model
):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        commercial_rides_enabled=False,
    )
    user = django_user_model.objects.create_user(
        username="treasnav",
        password="testpass123",
        membership_status="Full Member",
        treasurer=True,
    )

    client.login(username="treasnav", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Issue Commercial Ticket" not in response.content


@pytest.mark.django_db
def test_logsheet_drawer_hides_commercial_ticket_link_without_required_role(
    client, django_user_model
):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "content": "<p>Public</p>"},
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member</p>",
        },
    )
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="example.org",
        club_abbreviation="TC",
        commercial_rides_enabled=True,
    )
    user = django_user_model.objects.create_user(
        username="normalnav",
        password="testpass123",
        membership_status="Full Member",
    )

    client.login(username="normalnav", password="testpass123")
    response = client.get(reverse("home"))

    assert response.status_code == 200
    assert b"Issue Commercial Ticket" not in response.content
