"""Regression tests for Issue #1187: scope CMS print geometry to CMS documents.

The CMS page geometry (``@page`` + ``@media print`` rules) used to live in the
globally-loaded ``cms.css``, so it bled onto unrelated documents (syllabus,
logbook, member lists) and only "worked" for documents that happened to load
their own ``@page`` rule after it. It is now isolated in ``print_cms.css``,
loaded with ``media="print"`` only on the CMS article/homepage templates.

These tests assert the scoping at the HTML/CSS level so the isolation does not
regress (the actual rendered margins are verified by the Playwright e2e runs).
"""

import re

import pytest
from django.conf import settings
from django.urls import reverse

from cms.models import HomePageContent, Page
from instructors.models import SyllabusDocument


def _linked_print_sheet(html: bytes, sheet: str) -> bool:
    """True if a ``<link>`` tag references ``sheet`` with ``media="print"``."""
    text = html.decode()
    for tag in re.findall(r"<link\b[^>]*>", text, re.IGNORECASE):
        if sheet in tag and 'media="print"' in tag:
            return True
    return False


@pytest.mark.django_db
def test_cms_page_links_print_cms_sheet(client):
    page = Page.objects.create(
        title="Club History",
        slug="club-history",
        content="<p>History</p>",
        is_public=True,
    )
    url = reverse("cms:cms_page", kwargs={"path": page.slug})
    resp = client.get(url)
    assert resp.status_code == 200
    assert _linked_print_sheet(resp.content, "print_cms.css")


@pytest.mark.django_db
def test_cms_homepage_links_print_cms_sheet(client):
    HomePageContent.objects.update_or_create(
        slug="home",
        defaults={"title": "Home", "audience": "public", "content": "<p>lead</p>"},
    )
    resp = client.get("/")
    assert resp.status_code == 200
    assert _linked_print_sheet(resp.content, "print_cms.css")


@pytest.mark.django_db
def test_syllabus_keeps_its_own_print_sheet(client):
    body = "<p>Syllabus content.</p>"
    SyllabusDocument.objects.create(slug="header", title="Header", content=body)
    SyllabusDocument.objects.create(slug="materials", title="Materials", content=body)
    resp = client.get(reverse("public_syllabus_full"))
    assert resp.status_code == 200
    assert _linked_print_sheet(resp.content, "print_syllabus.css")
    # The CMS geometry must NOT leak onto the syllabus page.
    assert not _linked_print_sheet(resp.content, "print_cms.css")


def test_global_cms_css_has_no_page_rule():
    """The root cause of #1187: an unnamed @page rule in the global cms.css.

    It must stay out of cms.css so it cannot bleed onto unrelated documents.
    """
    css_path = settings.BASE_DIR / "static" / "css" / "cms.css"
    css = css_path.read_text(encoding="utf-8")
    assert "@page" not in css
