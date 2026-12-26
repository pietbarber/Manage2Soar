"""Regression tests for the extracted shared PDF viewer include (issue #1235).

The accordion PDF block in ``cms/page.html`` was extracted into the
parameterized ``cms/includes/pdf_viewer.html`` include. These tests pin the
properties the extraction must preserve: per-document unique container IDs,
links to the access-controlled endpoint, and removal of the legacy global
selector script (which could break on pages with multiple viewers or other
accordions).
"""

import pytest
from django.urls import reverse

from cms.models import Document, Page

pytestmark = pytest.mark.django_db


@pytest.fixture
def page_with_documents(db):
    page = Page.objects.create(title="Docs", slug="viewer-docs")
    documents = [
        Document.objects.create(page=page, title="One", file="cms/viewer-docs/one.pdf"),
        Document.objects.create(page=page, title="Two", file="cms/viewer-docs/two.pdf"),
    ]
    return page, documents


def test_multiple_documents_get_unique_viewer_containers(client, page_with_documents):
    page, documents = page_with_documents
    response = client.get(reverse("cms:cms_page", kwargs={"path": page.slug}))

    assert response.status_code == 200
    content = response.content.decode()
    for index, document in enumerate(documents, start=1):
        # Each viewer instance owns a uniquely identified container and its
        # own open-in-new-tab link to the controlled endpoint.
        assert f'id="pdfContainer{index}"' in content
        assert f'id="pdfContainer{index}_fallback"' in content
        pdf_url = reverse("cms:document_pdf", args=[document.pk])
        assert content.count(f'data-pdf-url="{pdf_url}"') == 1
    assert content.count("data-pdf-url") == 2


def test_legacy_global_selector_script_removed(client, page_with_documents):
    page, _ = page_with_documents
    response = client.get(reverse("cms:cms_page", kwargs={"path": page.slug}))

    content = response.content.decode()
    # The old implementation attached one global click handler to every
    # .accordion-button on the page; the include scopes wiring per container.
    assert "querySelectorAll('.accordion-button')" not in content
    # Per-instance scripts remain (one per viewer).
    assert "container.dataset.viewerBound" in content


def test_viewer_container_ids_do_not_collide_with_document_ids(
    client, page_with_documents
):
    # Container numbering is positional (1-based), independent of document
    # primary keys, so ids stay stable regardless of deletion order.
    page, _ = page_with_documents
    response = client.get(reverse("cms:cms_page", kwargs={"path": page.slug}))

    content = response.content.decode()
    assert 'id="pdfContainer1"' in content
    assert 'id="pdfContainer2"' in content
