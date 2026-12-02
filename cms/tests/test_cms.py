import pytest
from django.contrib.auth import get_user_model

from cms.models import HomePageContent
from members.utils.membership import clear_active_membership_statuses_cache
from siteconfig.models import MembershipStatus

User = get_user_model()


@pytest.mark.django_db
def test_create_homepage_content():
    HomePageContent.objects.create(
        title="Test Page", slug="test-page", content="<p>Hello</p>"
    )
    assert HomePageContent.objects.filter(slug="test-page").exists()


@pytest.mark.django_db
def test_homepagecontent_slug_unique():
    HomePageContent.objects.create(title="Page1", slug="unique-slug", content="A")
    with pytest.raises(Exception):
        HomePageContent.objects.create(title="Page2", slug="unique-slug", content="B")


@pytest.mark.django_db
def test_homepagecontent_view_visitor(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Test", "content": "<p>Hi Visitor</p>"},
    )
    response = client.get("/")
    assert response.status_code == 200
    assert b"Hi Visitor" in response.content


@pytest.mark.django_db
def test_homepagecontent_view_logged_in(client, django_user_model):
    django_user_model.objects.create_user(
        username="user", password="pass", membership_status="Full Member"
    )
    client.login(username="user", password="pass")
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Test",
            "audience": "member",
            "content": "<p>Hi User</p>",
        },
    )
    response = client.get("/")
    assert response.status_code == 200
    assert b"Hi User" in response.content


@pytest.mark.django_db
def test_homepagecontent_view_logged_in_with_custom_active_status(
    client, django_user_model
):
    MembershipStatus.objects.create(name="Club Pilot", is_active=True, sort_order=10)
    clear_active_membership_statuses_cache()

    django_user_model.objects.create_user(
        username="custommember", password="pass", membership_status="Club Pilot"
    )
    client.login(username="custommember", password="pass")
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Test",
            "audience": "member",
            "content": "<p>Hi Custom User</p>",
        },
    )
    response = client.get("/")
    assert response.status_code == 200
    assert b"Hi Custom User" in response.content


@pytest.mark.django_db
def test_homepagecontent_public_override_for_logged_in_member(
    client, django_user_model
):
    django_user_model.objects.create_user(
        username="member", password="pass", membership_status="Full Member"
    )
    client.login(username="member", password="pass")
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={
            "title": "Public Home",
            "audience": "public",
            "content": "<p>Public Content</p>",
        },
    )
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member Content</p>",
        },
    )

    response = client.get("/?view=public")
    assert response.status_code == 200
    assert b"Public Content" in response.content
    assert b"Member Content" not in response.content


@pytest.mark.django_db
def test_homepagecontent_public_override_falls_back_when_public_missing(
    client, django_user_model
):
    django_user_model.objects.create_user(
        username="member2", password="pass", membership_status="Full Member"
    )
    client.login(username="member2", password="pass")
    # This test requires the public home page to be absent; the seed
    # migration (0022) creates one, so remove it first.
    HomePageContent.objects.filter(slug="home").delete()
    HomePageContent.objects.update_or_create(
        slug="member-home",
        defaults={
            "title": "Member Home",
            "audience": "member",
            "content": "<p>Member Fallback</p>",
        },
    )

    response = client.get("/?view=public")
    assert response.status_code == 200
    assert b"Member Fallback" in response.content


@pytest.mark.django_db
def test_homepage_template_does_not_render_hardcoded_h1(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={
            "title": "Skyline Soaring Club",
            "audience": "public",
            "content": "<p>Homepage body content</p>",
        },
    )

    response = client.get("/")
    assert response.status_code == 200
    assert b'<h1 style="margin:0">Skyline Soaring Club</h1>' not in response.content


@pytest.mark.django_db
def test_homepagecontent_404(client):
    # Since there is no detail view, just check a non-existent path returns 404
    response = client.get("/nonexistent-path/")
    assert response.status_code == 404


@pytest.mark.django_db
def test_homepage_anonymous_renders_public_footer(client):
    """Anonymous visitors see the public footer linked into the front page."""
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={
            "title": "Home",
            "audience": "public",
            "content": "<p>Visitor home</p>",
        },
    )
    HomePageContent.objects.update_or_create(
        slug="public-footer",
        defaults={
            "title": "Public Footer",
            "audience": "public",
            "content": "<p>Public footer for visitors</p>",
        },
    )

    response = client.get("/")

    assert response.status_code == 200
    assert b"Visitor home" in response.content
    assert b"Public footer for visitors" in response.content
    assert b"Powered by" in response.content


@pytest.mark.django_db
def test_homepage_anonymous_footer_row_when_public_footer_missing(client):
    """Without a public footer the copyright/Powered-by row still renders."""
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={
            "title": "Home",
            "audience": "public",
            "content": "<p>Visitor home</p>",
        },
    )
    # This test requires the public footer to be absent; the seed
    # migration (0022) creates one, so remove it first.
    HomePageContent.objects.filter(slug="public-footer").delete()

    response = client.get("/")

    assert response.status_code == 200
    assert b"Visitor home" in response.content
    assert b"Powered by" in response.content
