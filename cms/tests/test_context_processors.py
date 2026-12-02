"""
Tests for cms.context_processors — specifically the google_oauth_configured flag
and its effect on the login page template.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.template import Context, Template
from django.test import override_settings
from django.test.client import RequestFactory
from django.urls import reverse

from cms.context_processors import _dedupe_resource_items, footer_content
from cms.models import HomePageContent, Page
from siteconfig.models import SiteConfiguration

User = get_user_model()


@pytest.fixture(autouse=True)
def clear_siteconfig_cache_between_tests():
    cache.clear()


@pytest.mark.django_db
def test_google_oauth_configured_true_when_key_set(client):
    """google_oauth_configured is True when SOCIAL_AUTH_GOOGLE_OAUTH2_KEY is set."""
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY="fake-key"):
        response = client.get(reverse("login"))
    assert response.context["google_oauth_configured"] is True


@pytest.mark.django_db
def test_google_oauth_configured_false_when_key_missing(client):
    """google_oauth_configured is False when SOCIAL_AUTH_GOOGLE_OAUTH2_KEY is None."""
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY=None):
        response = client.get(reverse("login"))
    assert response.context["google_oauth_configured"] is False


@pytest.mark.django_db
def test_login_page_shows_google_button_when_configured(client):
    """The login page renders the Sign in with Google button when OAuth is configured."""
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY="fake-key"):
        response = client.get(reverse("login"))
    assert b"Sign in with Google" in response.content


@pytest.mark.django_db
def test_login_page_hides_google_button_when_not_configured(client):
    """The login page omits the Sign in with Google button when OAuth is not configured."""
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY=None):
        response = client.get(reverse("login"))
    assert b"Sign in with Google" not in response.content


@pytest.mark.django_db
def test_login_page_renders_post_form_for_google_oauth(client):
    """social-auth-app-django 6.0+ requires POST for social:begin, so the login
    page must render a POST form (with CSRF token) instead of a GET link."""
    action = reverse("social:begin", args=["google-oauth2"])
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY="fake-key"):
        response = client.get(reverse("login"), {"next": "/members/"})
    page = response.content.decode()
    form_match = re.search(
        rf'<form method="post" action="{re.escape(action)}"[^>]*>(.*?)</form>',
        page,
        flags=re.DOTALL,
    )
    assert form_match is not None
    google_form = form_match.group(1)
    assert 'name="csrfmiddlewaretoken"' in google_form
    assert 'name="next" value="/members/"' in google_form


@pytest.mark.django_db
def test_social_begin_rejects_get_request(client):
    """social-auth-app-django 6.0+ only accepts POST for social:begin, so a
    plain GET is rejected with 405 (Method Not Allowed) rather than redirected
    to the provider."""
    with override_settings(SOCIAL_AUTH_GOOGLE_OAUTH2_KEY="fake-key"):
        response = client.get(reverse("social:begin", args=["google-oauth2"]))
    assert response.status_code == 405


@pytest.mark.django_db
def test_resources_nav_includes_document_root_for_anonymous():
    request = RequestFactory().get("/")
    request.user = AnonymousUser()

    context = footer_content(request)
    titles = [item["title"] for item in context["resources_nav_items"]]

    assert "Document Root" in titles


@pytest.mark.django_db
def test_resources_nav_includes_promoted_public_page_for_anonymous():
    Page.objects.create(
        title="Weather",
        slug="weather",
        is_public=True,
        promote_to_navbar=True,
        navbar_rank=5,
        navbar_title="Weather Links",
    )

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Weather Links" in titles

    weather_item = next(
        item
        for item in context["resources_nav_items"]
        if item["title"] == "Weather Links"
    )
    assert weather_item.get("is_promoted") is True


@pytest.mark.django_db
def test_resources_nav_excludes_private_promoted_page_for_anonymous():
    Page.objects.create(
        title="Board Docs",
        slug="board-docs",
        is_public=False,
        promote_to_navbar=True,
        navbar_rank=6,
    )

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Board Docs" not in titles


@pytest.mark.django_db
def test_resources_nav_excludes_member_utility_links_for_anonymous():
    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Gliders and Towplanes" not in titles
    assert "Report Website Issue" not in titles
    assert "Safety Suggestion Box" not in titles
    assert "Safety Dashboard" not in titles
    assert "Suggestion Box Reports" not in titles
    assert "Webcam" not in titles


@pytest.mark.django_db
def test_resources_nav_includes_member_only_links_for_active_member():
    member = User.objects.create_user(
        username="member_nav",
        password="testpass123",
        membership_status="Full Member",
    )
    SiteConfiguration.objects.create(
        club_name="Test Club",
        domain_name="test.example.com",
        club_abbreviation="TC",
        webcam_snapshot_url="https://example.com/webcam.jpg",
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Report Website Issue" in titles
    assert "Safety Suggestion Box" in titles
    assert "Webcam" in titles


@pytest.mark.django_db
def test_resources_nav_includes_member_footer_links_for_active_member():
    member = User.objects.create_user(
        username="member_footer_links",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": (
                '<p><a href="https://example.com/weather">Weather</a> '
                '<a href="https://www.weglide.org">WeGlide</a></p>'
            ),
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Weather" in titles
    assert "WeGlide" in titles


@pytest.mark.django_db
def test_resources_nav_adds_divider_only_when_promoted_and_utility_links_exist():
    member = User.objects.create_user(
        username="member_divider_present",
        password="testpass123",
        membership_status="Full Member",
    )
    Page.objects.create(
        title="Promoted Public",
        slug="promoted-public",
        is_public=True,
        promote_to_navbar=True,
        navbar_rank=10,
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    divider_items = [
        item for item in context["resources_nav_items"] if item.get("is_divider")
    ]
    assert len(divider_items) == 1

    promoted_index = next(
        idx
        for idx, item in enumerate(context["resources_nav_items"])
        if item.get("is_promoted")
    )
    divider_index = next(
        idx
        for idx, item in enumerate(context["resources_nav_items"])
        if item.get("is_divider")
    )
    utility_index = next(
        idx
        for idx, item in enumerate(context["resources_nav_items"])
        if item["title"] == "Report Website Issue"
    )

    assert promoted_index < divider_index < utility_index


@pytest.mark.django_db
def test_resources_nav_omits_divider_when_no_promoted_pages():
    member = User.objects.create_user(
        username="member_divider_absent_no_promoted",
        password="testpass123",
        membership_status="Full Member",
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    divider_items = [
        item for item in context["resources_nav_items"] if item.get("is_divider")
    ]
    assert divider_items == []


@pytest.mark.django_db
def test_resources_nav_dedupes_report_issue_link_from_footer():
    member = User.objects.create_user(
        username="member_footer_dedupe",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": '<p><a href="/cms/feedback/">Report Website Issue</a></p>',
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    report_issue_items = [
        item
        for item in context["resources_nav_items"]
        if item["url"] == "/cms/feedback/"
    ]
    assert len(report_issue_items) == 1


def test_dedupe_resource_items_keeps_only_divider_for_url_less_items():
    items = [
        {"title": "Document Root", "url": "/cms/", "rank": 0},
        {"title": "Divider", "url": None, "rank": 800, "is_divider": True},
        {"title": "Malformed", "url": None, "rank": 810},
        {"title": "Report Website Issue", "url": "/cms/feedback/", "rank": 910},
        {
            "title": "Report Website Issue Duplicate",
            "url": "/cms/feedback/",
            "rank": 911,
        },
    ]

    deduped = _dedupe_resource_items(items)

    assert {"title": "Malformed", "url": None, "rank": 810} not in deduped
    assert any(item.get("is_divider") for item in deduped)
    assert len([item for item in deduped if item.get("url") == "/cms/feedback/"]) == 1


def test_resources_template_treats_title_dashes_as_link_without_is_divider():
    template = Template(
        """
                {% for item in resources_nav_items %}
                    {% if item.is_divider %}
                        <hr class=\"dropdown-divider\">
                    {% else %}
                        <a class=\"dropdown-item\" href=\"{{ item.url }}\">{{ item.title }}</a>
                    {% endif %}
                {% endfor %}
                """
    )

    rendered = template.render(
        Context(
            {
                "resources_nav_items": [
                    {"title": "---", "url": "/cms/dashes-page/", "rank": 10},
                ]
            }
        )
    )

    assert 'href="/cms/dashes-page/"' in rendered
    assert "dropdown-divider" not in rendered


@pytest.mark.django_db
def test_resources_nav_includes_safety_team_links_for_safety_officer():
    safety_officer = User.objects.create_user(
        username="safety_nav",
        password="testpass123",
        membership_status="Full Member",
    )
    safety_officer.safety_officer = True
    safety_officer.save()
    permission = Permission.objects.get(
        content_type=ContentType.objects.get(app_label="members", model="safetyreport"),
        codename="access_safety_reports",
    )
    safety_officer.user_permissions.add(permission)

    request = RequestFactory().get("/")
    request.user = safety_officer
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Safety Dashboard" in titles
    assert "Suggestion Box Reports" in titles


@pytest.mark.django_db
def test_resources_nav_filters_unsafe_footer_link_schemes():
    member = User.objects.create_user(
        username="member_footer_schemes",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": (
                '<p><a href="javascript:alert(1)">Bad JS</a> '
                '<a href="data:text/plain,boom">Bad Data</a> '
                '<a href="/cms/feedback/">Good Relative</a> '
                '<a href="https://example.com/weather">Good HTTPS</a></p>'
            ),
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    urls = [item["url"] for item in context["resources_nav_items"]]
    assert "Bad JS" not in titles
    assert "Bad Data" not in titles
    assert "Good HTTPS" in titles
    assert "/cms/feedback/" in urls


@pytest.mark.django_db
def test_resources_nav_filters_protocol_relative_footer_links():
    member = User.objects.create_user(
        username="member_footer_protocol_relative",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": (
                '<p><a href="//evil.example/tracker">Bad Protocol Relative</a> '
                '<a href="/cms/feedback/">Good Relative</a></p>'
            ),
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    urls = [item["url"] for item in context["resources_nav_items"]]
    assert "Bad Protocol Relative" not in titles
    assert "/cms/feedback/" in urls


@pytest.mark.django_db
def test_resources_nav_filters_whitespace_prefixed_unsafe_links():
    member = User.objects.create_user(
        username="member_footer_whitespace_unsafe",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": (
                '<p><a href=" javascript:alert(1)">Bad JS Space</a> '
                '<a href=" //evil.example/path">Bad Proto Space</a> '
                '<a href=" https://example.com/weather ">Good HTTPS Space</a></p>'
            ),
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Bad JS Space" not in titles
    assert "Bad Proto Space" not in titles
    assert "Good HTTPS Space" in titles


@pytest.mark.django_db
def test_resources_nav_normalizes_whitespace_for_footer_url_dedupe():
    member = User.objects.create_user(
        username="member_footer_whitespace_dedupe",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Footer",
            "audience": "member",
            "content": '<p><a href=" /cms/feedback/ ">Report Website Issue Footer</a></p>',
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    report_issue_items = [
        item
        for item in context["resources_nav_items"]
        if item["url"] == "/cms/feedback/"
    ]
    assert len(report_issue_items) == 1


@pytest.mark.django_db
def test_resources_nav_ignores_promoted_pages_with_null_rank():
    page = Page.objects.create(
        title="Ranked Page",
        slug="ranked-page",
        is_public=True,
        promote_to_navbar=True,
        navbar_rank=10,
    )
    Page.objects.filter(pk=page.pk).update(navbar_rank=None)

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Ranked Page" not in titles


@pytest.mark.django_db
def test_footer_content_falls_back_to_minimal_resources_for_anonymous(monkeypatch):
    request = RequestFactory().get("/")
    request.user = AnonymousUser()

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated build failure")

    monkeypatch.setattr("cms.context_processors._build_resources_nav_items", _raise)

    context = footer_content(request)

    assert context["resources_nav_items"] == [
        {"title": "Document Root", "url": reverse("cms:resources"), "rank": 0}
    ]


@pytest.mark.django_db
def test_footer_content_falls_back_to_minimal_resources_for_authenticated(
    monkeypatch,
):
    member = User.objects.create_user(
        username="member_minimal_fallback",
        password="testpass123",
        membership_status="Full Member",
    )
    request = RequestFactory().get("/")
    request.user = member

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated build failure")

    monkeypatch.setattr("cms.context_processors._build_resources_nav_items", _raise)

    context = footer_content(request)

    assert context["resources_nav_items"] == [
        {"title": "Document Root", "url": reverse("cms:resources"), "rank": 0}
    ]


@pytest.mark.django_db
def test_footer_content_logs_when_resources_build_fails(monkeypatch, caplog):
    request = RequestFactory().get("/")
    request.user = AnonymousUser()

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated build failure")

    monkeypatch.setattr("cms.context_processors._build_resources_nav_items", _raise)

    with caplog.at_level("ERROR"):
        footer_content(request)

    assert "Failed to build resources navigation items; using fallback" in caplog.text


@pytest.mark.django_db
def test_footer_content_logs_when_footer_query_fails(monkeypatch, caplog):
    member = User.objects.create_user(
        username="member_footer_query_fail",
        password="testpass123",
        membership_status="Full Member",
    )
    request = RequestFactory().get("/")
    request.user = member

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated footer query failure")

    monkeypatch.setattr(HomePageContent.objects, "filter", _raise)

    with caplog.at_level("ERROR"):
        context = footer_content(request)

    assert "Failed to load footer content; using minimal resources" in caplog.text
    assert context["resources_nav_items"] == [
        {"title": "Document Root", "url": reverse("cms:resources"), "rank": 0}
    ]


@pytest.mark.django_db
def test_anonymous_gets_public_footer():
    """Anonymous visitors are given the public footer (issue #1172)."""
    HomePageContent.objects.update_or_create(
        slug="public-footer",
        defaults={
            "title": "Public Footer",
            "audience": "public",
            "content": "<p>Public footer content</p>",
        },
    )

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    assert context["footer_content"] is not None
    assert context["footer_content"].slug == "public-footer"


@pytest.mark.django_db
def test_anonymous_never_gets_member_footer():
    """The member footer must not leak to anonymous visitors."""
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Member Footer",
            "audience": "member",
            "content": "<p>Member only footer</p>",
        },
    )
    HomePageContent.objects.filter(slug="public-footer").delete()

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    assert context["footer_content"] is None


@pytest.mark.django_db
def test_authenticated_member_still_gets_member_footer():
    """Authenticated members keep receiving the member footer (unchanged)."""
    member = User.objects.create_user(
        username="footer_member",
        password="testpass123",
        membership_status="Full Member",
    )
    HomePageContent.objects.update_or_create(
        slug="footer",
        defaults={
            "title": "Member Footer",
            "audience": "member",
            "content": "<p>Member footer</p>",
        },
    )
    HomePageContent.objects.update_or_create(
        slug="public-footer",
        defaults={
            "title": "Public Footer",
            "audience": "public",
            "content": "<p>Public footer</p>",
        },
    )

    request = RequestFactory().get("/")
    request.user = member
    context = footer_content(request)

    assert context["footer_content"] is not None
    assert context["footer_content"].slug == "footer"


@pytest.mark.django_db
def test_anonymous_footer_fails_safely_when_query_raises(monkeypatch, caplog):
    """A DB error loading the public footer degrades to a minimal Resources list."""
    request = RequestFactory().get("/")
    request.user = AnonymousUser()

    def _raise(*args, **kwargs):
        raise RuntimeError("simulated footer query failure")

    monkeypatch.setattr(HomePageContent.objects, "filter", _raise)

    with caplog.at_level("ERROR"):
        context = footer_content(request)

    assert context["footer_content"] is None
    assert context["resources_nav_items"] == [
        {"title": "Document Root", "url": reverse("cms:resources"), "rank": 0}
    ]
    assert "Failed to load footer content; using minimal resources" in caplog.text


@pytest.mark.django_db
def test_public_footer_links_not_in_resources_nav():
    """Public footer links do not feed the member-only Resources drawer."""
    HomePageContent.objects.update_or_create(
        slug="public-footer",
        defaults={
            "title": "Public Footer",
            "audience": "public",
            "content": (
                '<p><a href="https://example.com/public-link">Public Link</a></p>'
            ),
        },
    )

    request = RequestFactory().get("/")
    request.user = AnonymousUser()
    context = footer_content(request)

    titles = [item["title"] for item in context["resources_nav_items"]]
    assert "Public Link" not in titles
