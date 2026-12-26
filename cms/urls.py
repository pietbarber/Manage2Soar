"""URL routes for the ``cms`` app, mounted under ``/cms/``.

The catch-all ``cms_page`` pattern is last and has to stay last: it matches
any slash-separated slug path except the prefixes named in its negative
lookahead. A new fixed route whose first segment is not in that lookahead
must be placed above it. The home page and the root-level ``/contact/``
routes are wired to ``cms.views`` in ``manage2soar/urls.py``, not here.
"""

from django.urls import path, re_path

from . import views

app_name = "cms"

urlpatterns = [
    # CMS Resources index page at /cms/
    path("", views.cms_resources_index, name="resources"),
    path(
        "document-pdf/<int:document_id>/",
        views.document_pdf,
        name="document_pdf",
    ),
    path(
        "external-pdf-proxy/",
        views.external_pdf_proxy,
        name="external_pdf_proxy",
    ),
    path(
        "external-pdf-sign/",
        views.sign_external_pdf,
        name="external_pdf_sign",
    ),
    path(
        "pdf-viewer/<path:asset_path>",
        views.pdf_viewer_asset,
        name="pdf_viewer_asset",
    ),
    # CMS Edit pages
    path("edit/page/<int:page_id>/", views.edit_cms_page, name="edit_page"),
    path(
        "edit/homepage/<int:content_id>/",
        views.edit_homepage_content,
        name="edit_homepage",
    ),
    path("create/page/", views.create_cms_page, name="create_page"),
    # Site feedback URLs (Issue #117)
    path("feedback/", views.submit_feedback, name="feedback"),
    path("feedback/success/", views.feedback_success, name="feedback_success"),
    # Visitor contact URLs (Issue #70)
    path("contact/", views.contact, name="contact"),
    path("contact/success/", views.contact_success, name="contact_success"),
    # CMS page routing - supports up to MAX_CMS_DEPTH levels of nesting (Issue #596)
    # Single catch-all pattern handles any depth from 1 to 10 slug segments.
    # Excludes reserved paths (edit, create, admin, etc.) from CMS routing.
    re_path(
        r"^(?!(?:admin|debug|api|static|media|favicon\.ico|robots\.txt|feedback|contact|edit|create)/)(?P<path>[-\w]+(?:/[-\w]+)*)/$",
        views.cms_page,
        name="cms_page",
    ),
]
