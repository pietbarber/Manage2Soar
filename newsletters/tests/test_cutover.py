"""Cutover redirect tests (issue #1235, PR 5/5).

The cutover hook in ``cms.views.cms_page`` consults
``NEWSLETTER_CUTOVER_REDIRECTS`` before serving a legacy CMS page. These
tests pin the settled policy: an enabled, correctly-configured entry 302s
to the newsletter app route with no-store headers -- but only for a
requester who passes the legacy page's own access rules; everything else
-- unmapped slug, malformed entry, missing publication, disabled
publication, non-object config, a reader the legacy rules gate out --
falls through to the untouched legacy page (the rollback and privacy
path) instead of erroring or misrouting. The redirect Location
must always be an app route, never a storage URL, so a redirect can never
leak private storage. System check E004 is covered against the same
malformed shapes.

Legacy slugs here are test fixtures only; the app never hardcodes any.
"""

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.shortcuts import resolve_url
from django.test import override_settings
from django.urls import Resolver404, resolve, reverse

from cms.models import Page, PageRolePermission
from newsletters.checks import check_newsletter_cutover_config
from newsletters.cutover import validate_cutover_entry
from newsletters.models import NewsletterPublication

pytestmark = pytest.mark.django_db

NO_STORE = "private, no-store"
LEGACY_SLUG = "legacy-newsletter-page"


@pytest.fixture
def legacy_page(db):
    """A public legacy CMS page, as the cms catch-all would serve it."""
    return Page.objects.create(title="Newsletter", slug=LEGACY_SLUG)


@pytest.fixture
def publication(db):
    page = Page.objects.create(title="Newsletter HQ", slug="newsletter-hq")
    return NewsletterPublication.objects.create(
        page=page, enabled=True, display_name="Skylines"
    )


def landing_url(publication):
    return reverse("newsletters:publication_landing", args=[publication.pk])


def get_legacy(client, make_member, slug=LEGACY_SLUG):
    """GET a legacy slug as an active member and return the response."""
    client.force_login(make_member("cutover-reader"))
    return client.get(f"/cms/{slug}/")


# ---------------------------------------------------------------------------
# Fall-through: legacy pages keep serving unless cutover is fully configured
# ---------------------------------------------------------------------------


def test_default_config_serves_legacy_page(client, legacy_page, make_member):
    """The empty default (no env var set) must have zero effect."""
    response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_unmapped_slug_serves_legacy_page(
    client, legacy_page, publication, make_member
):
    """A configured mapping for a *different* slug leaves this one alone."""
    config = {"some-other-page": {"publication": publication.pk, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_missing_publication_serves_legacy_page(
    client, legacy_page, publication, make_member
):
    """A configured publication pk that does not exist must not 500 or redirect."""
    config = {LEGACY_SLUG: {"publication": publication.pk + 1000, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_disabled_publication_serves_legacy_page(
    client, legacy_page, publication, make_member
):
    """Policy: the cutover layer is off when the publication is disabled."""
    publication.enabled = False
    publication.save()
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_non_dict_config_serves_legacy_page(client, legacy_page, make_member):
    """Defensive: a non-object setting value (however set) falls through."""
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=["not", "a", "dict"]):
        response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_non_dict_config_logs_warning(client, legacy_page, make_member, caplog):
    """Regression (PR review, issue #1235): a present-but-non-object setting
    must be visible in the logs. The settings parse only guards JSON
    syntax, so a parseable non-object value would otherwise silence every
    redirect with no operator signal."""
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=["not", "a", "dict"]):
        with caplog.at_level("WARNING", logger="newsletters.cutover"):
            response = get_legacy(client, make_member)
    assert response.status_code == 200
    assert any(
        "not a JSON object" in record.getMessage()
        for record in caplog.records
        if record.name == "newsletters.cutover"
    )


def test_unmapped_slug_and_null_config_stay_silent(
    client, legacy_page, make_member, caplog
):
    """Silence is reserved for the normal fail-safe states: an unmapped
    slug and an explicitly-null setting must not produce cutover warnings
    (the null case is flagged by E004 at check time instead)."""
    client.force_login(make_member("cutover-reader"))
    with caplog.at_level("WARNING", logger="newsletters.cutover"):
        client.get(f"/cms/{LEGACY_SLUG}/")
        with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=None):
            client.get(f"/cms/{LEGACY_SLUG}/")
    assert not [r for r in caplog.records if r.name == "newsletters.cutover"]


@pytest.mark.parametrize(
    "entry",
    [
        "not-a-dict",  # entry is not an object at all
        {"publication": "1", "target": "landing"},  # publication as string
        {"publication": True, "target": "landing"},  # bool is not an int here
        {"publication": 0, "target": "landing"},  # non-positive pk
        {"publication": 1, "target": "nope"},  # unknown target
        {"publication": 1, "target": ["landing"]},  # unhashable: list
        {"publication": 1, "target": {"name": "landing"}},  # unhashable: object
        {"publication": 1, "target": "year"},  # year target without year
        {"publication": 1, "target": "year", "year": 1899},  # year below range
        {"publication": 1, "target": "decade", "decade": 1995},  # not a decade
    ],
)
def test_malformed_entry_serves_legacy_page(client, legacy_page, make_member, entry):
    """Malformed entries fall through to the legacy page (fail-safe).

    The pks in these fixtures are irrelevant: a malformed entry is
    rejected before any publication lookup happens.
    """
    config = {LEGACY_SLUG: entry}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    assert response.status_code == 200


def test_other_cms_pages_unaffected_by_config(
    client, legacy_page, publication, make_member
):
    """The hook is slug-scoped: unrelated pages serve exactly as before."""
    other = Page.objects.create(title="About", slug="about-us")
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    client.force_login(make_member("cutover-reader"))
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{other.slug}/")
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Redirects: fully-configured entries 302 to app routes
# ---------------------------------------------------------------------------


def _assert_redirect(response, publication, expected_location):
    assert response.status_code == 302
    assert response["Location"] == expected_location
    # Never a storage URL: every Location is an app route.
    assert response["Location"].startswith("/newsletters/")
    assert response["Cache-Control"] == NO_STORE


def test_landing_redirect(client, legacy_page, publication, make_member):
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    _assert_redirect(response, publication, landing_url(publication))


def test_archive_redirect(client, legacy_page, publication, make_member):
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "archive"}}
    expected = reverse("newsletters:archive_index", args=[publication.pk])
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    _assert_redirect(response, publication, expected)


def test_year_redirect(client, legacy_page, publication, make_member):
    config = {
        LEGACY_SLUG: {
            "publication": publication.pk,
            "target": "year",
            "year": 1995,
        }
    }
    expected = reverse("newsletters:archive_year", args=[publication.pk, 1995])
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    _assert_redirect(response, publication, expected)


def test_decade_redirect(client, legacy_page, publication, make_member):
    config = {
        LEGACY_SLUG: {
            "publication": publication.pk,
            "target": "decade",
            "decade": 1990,
        }
    }
    expected = reverse("newsletters:archive_decade", args=[publication.pk, 1990])
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    _assert_redirect(response, publication, expected)


def test_nested_legacy_slug_redirect(client, make_member, publication):
    """The hook sees the whole slash-separated path, matching the catch-all."""
    slug = "archive/legacy-newsletter-1990s"
    page = Page.objects.create(title="Newsletter", slug="archive")
    Page.objects.create(
        title="Newsletter 1990s", slug="legacy-newsletter-1990s", parent=page
    )
    config = {slug: {"publication": publication.pk, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member, slug=slug)
    _assert_redirect(response, publication, landing_url(publication))


def test_anonymous_gets_redirect_to_app_route(
    client, legacy_page, publication, make_member
):
    """A public legacy page passes the privacy gate even for anonymous
    readers; the redirect still reveals only the publication pk (already
    public in any enabled publication), and the app route re-checks its
    own access rules, redirecting anonymous readers to login.
    """
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{LEGACY_SLUG}/")
    assert response.status_code == 302
    assert response["Location"] == landing_url(publication)


def test_hostile_extra_entry_keys_cannot_steer_redirect(
    client, legacy_page, publication, make_member
):
    """Regression (PR review, issue #1235): extra keys in an entry are
    ignored -- only 'publication' and the target's own key are read, so a
    hostile 'url'/'next'/'target_path' cannot turn the Location into an
    off-site or storage URL."""
    entry = {
        "publication": publication.pk,
        "target": "landing",
        "url": "//evil.example/x",
        "next": "https://evil.example",
        "target_path": "/etc/passwd",
    }
    config = {LEGACY_SLUG: entry}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = get_legacy(client, make_member)
    _assert_redirect(response, publication, landing_url(publication))


def _is_login_redirect(response):
    """True for the legacy view's login redirect (not a cutover 302)."""
    login_path = resolve_url(settings.LOGIN_URL)
    return response.status_code == 302 and response["Location"].startswith(
        login_path + "?"
    )


def test_restricted_legacy_page_gates_readers_without_the_role(
    client, publication, make_member
):
    """Privacy gate (PR review, issue #1235): with a role-restricted legacy
    archive and a public publication anchor, a reader who fails the legacy
    access check must NOT follow the cutover to the broader destination.
    The redirect stays on the legacy path, which applies its own
    restriction (login redirect) exactly as before the cutover."""
    restricted = Page.objects.create(
        title="Newsletter", slug=LEGACY_SLUG, is_public=False
    )
    PageRolePermission.objects.create(page=restricted, role_name="director")
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    client.force_login(make_member("cutover-reader"))
    # Baseline: without cutover this member is gated by the legacy rules.
    baseline = client.get(f"/cms/{LEGACY_SLUG}/")
    assert _is_login_redirect(baseline)
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{LEGACY_SLUG}/")
    # Same gate, not a cutover redirect: the reader never reaches the
    # public anchor through the legacy URL.
    assert _is_login_redirect(response)
    assert response["Location"] != landing_url(publication)
    assert "Cache-Control" not in response  # not a cutover response


def test_restricted_legacy_page_redirects_readers_with_the_role(
    client, publication, make_member
):
    """A director passes the legacy restriction, so the cutover applies as
    configured and the app route re-checks its own access rules."""
    restricted = Page.objects.create(
        title="Newsletter", slug=LEGACY_SLUG, is_public=False
    )
    PageRolePermission.objects.create(page=restricted, role_name="director")
    config = {LEGACY_SLUG: {"publication": publication.pk, "target": "landing"}}
    director = make_member("cutover-director", director=True)
    director._sync_groups()
    client.force_login(director)
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{LEGACY_SLUG}/")
    assert response.status_code == 302
    assert response["Location"] == landing_url(publication)
    assert response["Cache-Control"] == NO_STORE


def test_ancestor_restricted_legacy_page_gates_readers_without_the_role(
    client, publication, make_member
):
    """Privacy gate, ancestor case: a public legacy page under a restricted
    parent stays restricted through the cutover -- the gate walks the full
    chain, mirroring the legacy view's own ancestor check."""
    parent = Page.objects.create(
        title="Archive", slug="archive-parent", is_public=False
    )
    PageRolePermission.objects.create(page=parent, role_name="director")
    Page.objects.create(title="Newsletter", slug=LEGACY_SLUG, parent=parent)
    nested = f"archive-parent/{LEGACY_SLUG}"
    config = {nested: {"publication": publication.pk, "target": "landing"}}
    client.force_login(make_member("cutover-reader"))
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{nested}/")
    assert _is_login_redirect(response)
    assert response["Location"] != landing_url(publication)

    # A director passes the ancestor restriction: the cutover applies.
    director = make_member("cutover-director", director=True)
    director._sync_groups()
    client.force_login(director)
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        response = client.get(f"/cms/{nested}/")
    assert response.status_code == 302
    assert response["Location"] == landing_url(publication)


# ---------------------------------------------------------------------------
# System check E004
# ---------------------------------------------------------------------------


def test_check_accepts_default_empty_config():
    assert check_newsletter_cutover_config(None) == []


def test_check_accepts_valid_config(publication):
    config = {
        "newsletter": {"publication": publication.pk, "target": "landing"},
        "newsletter-annual-1995": {
            "publication": publication.pk,
            "target": "year",
            "year": 1995,
        },
        "newsletter-1990s": {
            "publication": publication.pk,
            "target": "decade",
            "decade": 1990,
        },
        "newsletter-archive": {"publication": publication.pk, "target": "archive"},
        # Nested segments are servable by the cms catch-all route.
        "newsletter-archive/1995": {
            "publication": publication.pk,
            "target": "year",
            "year": 1995,
        },
    }
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        assert check_newsletter_cutover_config(None) == []


@pytest.mark.parametrize(
    "slug",
    [
        "",  # empty key
        "newsletter/",  # trailing slash: the catch-all appends its own
        "bad key",  # space outside [-\w]
        "bad,key",
        "bad,key/",
        "a//b",  # empty segment
        "admin/newsletter",  # reserved prefix, excluded by the catch-all
        "edit/newsletter",
        "admin",  # bare reserved word: /cms/admin/ is excluded by the
        "edit",  # catch-all's lookahead, so the redirect never fires
        "contact",  # and bare "contact" routes to a dedicated view
        "create",
        "api",
        "media",
        # First segments shadowed by named cms routes declared before the
        # catch-all (PR review iteration 3, issue #1235).
        "document-pdf/42",
        "pdf-viewer/newsletters/x.pdf",
        "external-pdf-proxy",
        "external-pdf-sign",
    ],
)
def test_check_reports_unreachable_slugs(slug):
    """Regression (PR review, issue #1235): a key the cms catch-all can
    never route to keeps its redirect silently inactive, so E004 must flag
    it even though the entry itself is well formed."""
    config = {slug: {"publication": 1, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        errors = check_newsletter_cutover_config(None)
    assert [e.id for e in errors] == ["newsletters.E004"]
    assert repr(slug) in errors[0].msg


def test_check_rejects_non_dict_config():
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS="landing"):
        errors = check_newsletter_cutover_config(None)
    assert [e.id for e in errors] == ["newsletters.E004"]


def test_check_rejects_explicit_null_config():
    """Regression (PR review, issue #1235): ``json.loads("null")`` yields
    None, so an explicitly-null setting is a malformed config, not an
    absent one. E004 must flag it like any other non-dict value (runtime
    stays fail-safe either way)."""
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=None):
        errors = check_newsletter_cutover_config(None)
    assert [e.id for e in errors] == ["newsletters.E004"]


def test_check_accepts_absent_setting(monkeypatch):
    """The ``_SETTING_UNSET`` sentinel branch: override_settings can only
    produce *present* values, so remove the setting outright to pin that a
    truly absent setting is the normal pre-cutover state, not an error."""
    monkeypatch.delattr(settings, "NEWSLETTER_CUTOVER_REDIRECTS")
    assert check_newsletter_cutover_config(None) == []


def test_check_is_registered_with_django():
    """Regression (PR review, issue #1235): E004 must run under
    ``manage.py check``, not only when called directly -- an unregistered
    check would let a malformed cutover config deploy silently."""
    config = {"admin": {"publication": 1, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        with pytest.raises(SystemCheckError) as exc_info:
            call_command("check")
    assert "newsletters.E004" in str(exc_info.value)


@pytest.mark.parametrize(
    "slug",
    [
        "newsletter",
        "newsletter-archive/1995",
        "adminx",  # reserved word with a suffix is a legitimate slug
        "create-page",
        "api_v2",
        "contacts",
        # Keys merely near a named route stay routable: document-pdf shadows
        # only integer last segments, the pdf routes are exact paths, and the
        # catch-all serves everything else.
        "document-pdf",
        "document-pdf/abc",
        "document-pdf/42/archive",
        # Unicode digits: Django's <int:> converter is ASCII-only, so the
        # named route does not shadow these and the catch-all serves them.
        "document-pdf/٤٢",
        "pdf-viewer",
        "external-pdf-proxy/foo",
        "external-pdf-sign/foo",
    ],
)
def test_cutover_accepted_slugs_actually_resolve(slug):
    """Parity guard (PR review, issue #1235): every slug the check accepts
    must resolve to the cms catch-all view in the real URLconf, so
    CUTOVER_SLUG_RE cannot drift away from cms/urls.py unnoticed."""
    config = {slug: {"publication": 1, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        assert check_newsletter_cutover_config(None) == []
    match = resolve(f"/cms/{slug}/")
    assert match.url_name == "cms_page"


@pytest.mark.parametrize(
    "slug",
    [
        "admin",
        "edit",
        "contact",  # resolves to a dedicated view, never the catch-all
        "create",
        "admin/newsletter",
        "api/anything",
        "document-pdf/42",
        "external-pdf-sign",
    ],
)
def test_cutover_rejected_slugs_never_reach_cms_page(slug):
    """Parity guard (PR review, issue #1235): the mirror of the test above
    -- keys E004 rejects must never resolve to the catch-all view."""
    config = {slug: {"publication": 1, "target": "landing"}}
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
        errors = check_newsletter_cutover_config(None)
    assert [e.id for e in errors] == ["newsletters.E004"]
    try:
        match = resolve(f"/cms/{slug}/")
    except Resolver404:
        match = None
    assert match is None or match.url_name != "cms_page"


@pytest.mark.parametrize(
    "entry",
    [
        "not-a-dict",
        {"publication": "1", "target": "landing"},
        {"publication": 1, "target": "nope"},
        {"publication": 1, "target": ["landing"]},
        {"publication": 1, "target": {"name": "landing"}},
        {"publication": 1, "target": "year"},
        {"publication": 1, "target": "year", "year": 2200},
        {"publication": 1, "target": "decade", "decade": 1995},
    ],
)
def test_check_reports_malformed_entries(entry):
    with override_settings(NEWSLETTER_CUTOVER_REDIRECTS={"bad-slug": entry}):
        errors = check_newsletter_cutover_config(None)
    assert [e.id for e in errors] == ["newsletters.E004"]
    assert "bad-slug" in errors[0].msg


@pytest.mark.parametrize(
    "target",
    [
        ["landing"],  # unhashable list from json.loads
        {"name": "landing"},  # unhashable object from json.loads
        3,
        None,
        True,
    ],
)
def test_validate_rejects_non_string_targets(target):
    """Regression (PR review, issue #1235): non-string targets report an
    error instead of raising TypeError from the dict membership test."""
    error = validate_cutover_entry("s", {"publication": 1, "target": target})
    assert error is not None
    assert "target" in error


def test_validate_accepts_well_formed_entries():
    assert validate_cutover_entry("s", {"publication": 1, "target": "landing"}) is None
    assert (
        validate_cutover_entry("s", {"publication": 1, "target": "year", "year": 1995})
        is None
    )
    assert (
        validate_cutover_entry(
            "s", {"publication": 1, "target": "decade", "decade": 1990}
        )
        is None
    )
    assert validate_cutover_entry("s", {"publication": 1, "target": "archive"}) is None
