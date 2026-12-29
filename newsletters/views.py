"""Reader-facing newsletter views (issue #1235, PR 2/5).

Every response this module returns directly -- HTML pages, redirects, 403s,
and PDF streams -- carries ``Cache-Control: private, no-store``: newsletter
content is access-controlled and can be unpublished, replaced, or have its
audience revoked at any time, so no cache (browser, proxy, or the PWA
service worker) may retain a copy. The raised ``Http404``s and
``require_GET``'s 405 are the exception: Django renders those error pages
through the default handler, without the header -- they carry no
newsletter content. The service worker additionally bypasses
``/newsletters/`` entirely (see static/js/service-worker.js); the header
covers every other cache layer.

Access rules (settled policy, issue #1235 revision):

- Reader access = the publication's anchor page ``can_user_access`` across
  the full ancestor chain (``can_access_publication``). A page that fails
  the chain redirects to login, mirroring the ``cms_page`` view.
- Disabled publications render an "unavailable" page for HTML routes and
  404 for the PDF endpoint. Disabling is a privacy/availability control,
  never an error and never an authorization bypass.
- Draft issues are visible only to newsletter managers (draft preview);
  other users get 403. Drafts never appear in listings or as the current
  issue.
- Editorial images embedded in summaries and intros (issue #1374 review)
  live in the same private storage alias under a publication-keyed prefix
  and are delivered by ``publication_media``, which re-checks page access
  on every request. Draft-status gating applies to issues, not to their
  stored images: once uploaded, an image is visible to the page-access
  audience even while the issue is a draft (policy approved by the
  project owner during the PR #1376 review; pinned by
  ``test_draft_issue_images_follow_page_access``). A disabled
  publication's images 404 for readers but stay previewable by newsletter
  managers, who can still configure it.
- Storage-backend failures (filesystem ``OSError`` and Google Cloud API
  errors alike, see ``newsletters.storage_errors``) on the image path are
  logged and reported as plain 404s / JSON errors, never as HTML 500s.

PDF delivery mirrors ``cms.views.document_pdf`` (GET-only, ``%PDF-`` magic
check, nosniff/SAMEORIGIN/CSP frame-ancestors headers) with three
deliberate divergences: no pdf.js CORS headers (the viewer embed is
same-origin only, unlike the pdf.js iframe which may be configured for a
separate origin), the mandatory ``Cache-Control: private, no-store``, and a
404 (not 403) when the stored object cannot be opened, so storage failures
are indistinguishable from a missing issue. Direct storage URLs are never
rendered, redirected to, or embedded anywhere.
"""

import logging
import mimetypes

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.files.storage import storages
from django.db.models import Count
from django.http import (
    FileResponse,
    Http404,
    HttpResponseForbidden,
)
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from newsletters.authorization import can_access_publication, can_manage_newsletters
from newsletters.models import (
    MAX_YEAR,
    MIN_YEAR,
    NewsletterIssue,
    NewsletterPublication,
)
from newsletters.storage_errors import STORAGE_ERRORS

logger = logging.getLogger(__name__)

# MIN_YEAR/MAX_YEAR come from the model so the archive year/decade route
# validation and the model field validators cannot drift apart; a bogus
# year can never produce an empty-but-valid page.


def _no_store(response):
    """Apply the newsletter privacy cache policy to ``response`` and return it."""
    response["Cache-Control"] = "private, no-store"
    return response


def _with_pdf_headers(response):
    """Apply the PDF security headers and the privacy policy, and return it.

    Used for every response the PDF endpoint returns directly (success
    stream and the not-a-PDF 403) so the 403 cannot become a vector for
    sniffing or framing.
    """
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    return _no_store(response)


def _access_denied(request):
    """Redirect to login, mirroring the ``cms_page`` view's denial behavior."""
    return redirect_to_login(request.get_full_path(), login_url=settings.LOGIN_URL)


def _publication_gate(request, publication):
    """Return the response for a blocked request, or None when allowed.

    Order matters: page access is evaluated before the enabled flag so the
    "unavailable" state reveals nothing to users who lack page access, and
    so disabling a publication can never be read as an authorization change.
    """
    if not can_access_publication(request.user, request, publication):
        return _access_denied(request)
    if not publication.enabled:
        return render(
            request,
            "newsletters/unavailable.html",
            {"publication": publication},
        )
    return None


def _issue_gate(request, issue):
    """Classify a reader's access to ``issue``.

    Returns ``(reason, publication)`` where reason is None (allowed),
    "access" (redirect to login), "disabled" (publication not enabled), or
    "draft" (issue unpublished and requester is not a newsletter manager).
    The PDF endpoint maps "disabled" to a 404 rather than an HTML page.
    """
    publication = issue.publication
    if not can_access_publication(request.user, request, publication):
        return "access", publication
    if not publication.enabled:
        return "disabled", publication
    if issue.status == NewsletterIssue.STATUS_DRAFT and not can_manage_newsletters(
        request.user, publication
    ):
        return "draft", publication
    return None, publication


def _get_issue(request, issue_pk):
    """Load an issue with the FKs the views need, or 404."""
    return get_object_or_404(
        NewsletterIssue.objects.select_related("publication", "publication__page"),
        pk=issue_pk,
    )


def _issue_page_title(issue):
    """Descriptive <title> for a public issue page (issue #1374 SEO).

    Headline-first so search engines and readers see the article, not a
    raw year-month; falls back to the month name when no headline is set.
    Django's autoescaping makes the editor-supplied headline safe to
    interpolate here.
    """
    if issue.headline:
        return f"{issue.headline} — {issue.publication.display_name}"
    return f"{issue.month_name} {issue.year} — {issue.publication.display_name}"


def _decades_for(publication):
    """Return published-issue year counts grouped into decades, newest first.

    Shared by the landing page and the archive index so both render the same
    decade navigation (issue #1374). Decades are plain multiples of ten
    within the model's year bounds -- no club-specific hardcoding -- and
    only years with at least one *published* issue appear, so drafts and
    empty gaps are never disclosed.
    """
    year_counts = (
        publication.issues.filter(status=NewsletterIssue.STATUS_PUBLISHED)
        .values("year")
        .annotate(count=Count("id"))
        .order_by("-year")
    )
    decades = []
    for entry in year_counts:
        decade = entry["year"] - entry["year"] % 10
        if not decades or decades[-1]["decade"] != decade:
            decades.append({"decade": decade, "years": []})
        decades[-1]["years"].append(entry)
    return decades


@require_GET
def publication_landing(request, publication_pk):
    """Landing page: intro, current issue (viewer expanded), archive links.

    The current issue is the newest published issue under the model's
    ``Meta.ordering`` (descending year, month, then edition order), so
    historical imports can never displace it.
    """
    publication = get_object_or_404(
        NewsletterPublication.objects.select_related("page"),
        pk=publication_pk,
    )
    error = _publication_gate(request, publication)
    if error is not None:
        return _no_store(error)

    published = publication.issues.filter(status=NewsletterIssue.STATUS_PUBLISHED)
    current_issue = published.first()
    return _no_store(
        render(
            request,
            "newsletters/publication_landing.html",
            {
                "publication": publication,
                "current_issue": current_issue,
                "current_pdf_url": (
                    reverse("newsletters:issue_pdf", args=[current_issue.pk])
                    if current_issue
                    else None
                ),
                "decades": _decades_for(publication),
            },
        )
    )


@require_GET
def issue_detail(request, issue_pk):
    """Permanent per-issue page: metadata, summary, viewer expanded.

    The URL is keyed by primary key only and stays valid under every
    metadata change, including a rename of the anchor page (the anchor is
    resolved through ``issue.publication.page``, never the URL).
    """
    issue = _get_issue(request, issue_pk)
    reason, publication = _issue_gate(request, issue)
    if reason == "access":
        return _no_store(_access_denied(request))
    if reason == "disabled":
        return _no_store(
            render(
                request,
                "newsletters/unavailable.html",
                {"publication": publication},
            )
        )
    if reason == "draft":
        return _no_store(
            HttpResponseForbidden("This newsletter issue has not been published.")
        )

    return _no_store(
        render(
            request,
            "newsletters/issue_detail.html",
            {
                "publication": publication,
                "issue": issue,
                "is_draft_preview": issue.status == NewsletterIssue.STATUS_DRAFT,
                "pdf_url": reverse("newsletters:issue_pdf", args=[issue.pk]),
                # Headline-first <title> for SEO (issue #1374); computed in
                # the view so the fallback logic stays testable Python.
                "page_title": _issue_page_title(issue),
            },
        )
    )


@require_GET
def issue_pdf(request, issue_pk):
    """Stream an issue's PDF through the private storage alias.

    Mirrors ``cms.views.document_pdf``'s response policy, except:
    - no CORS headers (the viewer embed is same-origin only, unlike the
      pdf.js iframe which may be configured for a separate origin),
    - ``Cache-Control: private, no-store`` is mandatory (issue #1235), and
    - an unopenable stored object 404s (document_pdf returns 403), so
      storage failures are indistinguishable from a missing issue; the
      OSError is logged with the storage path instead of surfaced.

    Draft PDFs stream only to newsletter managers; a disabled publication
    404s rather than rendering an HTML page as if it were a PDF.
    """
    issue = _get_issue(request, issue_pk)
    reason, publication = _issue_gate(request, issue)
    if reason == "access":
        return _no_store(_access_denied(request))
    if reason == "disabled":
        raise Http404("This newsletter is not available.")
    if reason == "draft":
        return _no_store(
            HttpResponseForbidden("This newsletter issue has not been published.")
        )
    # The field is required on every form, but rows written through
    # fixtures, imports, or raw queries could still carry an empty name.
    stored_name = issue.pdf.name or ""
    if not stored_name:
        raise Http404("This newsletter issue has no PDF attached.")

    stored_file = None
    try:
        stored_file = issue.pdf.open("rb")
        # Magic-header check before trusting the attachment, mirroring
        # document_pdf: never stream a non-PDF as application/pdf.
        if stored_file.read(5) != b"%PDF-":
            stored_file.close()
            logger.warning(
                "Newsletter issue %s: stored attachment is not a PDF (%s); "
                "refusing to stream it.",
                issue.pk,
                stored_name,
            )
            return _with_pdf_headers(
                HttpResponseForbidden("This file is not a valid PDF.")
            )
        stored_file.seek(0)
        response = FileResponse(
            stored_file,
            as_attachment=False,
            filename=stored_name.rsplit("/", 1)[-1],
            content_type="application/pdf",
        )
    except OSError:
        # The stored object is missing or unreadable: close any handle that
        # did open, log the storage path for diagnosis, but report a plain
        # 404 so readers (and attackers) see no storage details.
        if stored_file is not None:
            stored_file.close()
        logger.warning(
            "Newsletter issue %s: stored PDF could not be opened (%s).",
            issue.pk,
            stored_name,
            exc_info=True,
        )
        raise Http404("This newsletter issue is unavailable.")

    return _with_pdf_headers(response)


@require_GET
def publication_media(request, publication_pk, name):
    """Stream an editorial image from the private newsletters storage alias.

    Delivery endpoint for images uploaded through the gated TinyMCE upload
    (``manage_image_upload``): the access check runs on every request, so
    revoking page access cuts off embedded images too — unlike the generic
    public-media path the review flagged. Gate order mirrors the PDF
    endpoint: page access first (redirect to login), then the enabled
    flag, then storage errors as a logged 404 so failures are
    indistinguishable from a missing image.

    A disabled publication 404s for readers, but the management screens
    stay available while it is being configured and ``upload_editorial_image``
    accepts uploads there — so newsletter managers get a preview instead of
    the 404 (PR #1376 review P2); the reader gate is unchanged, and the
    preview still requires page access and carries no-store.

    The existence check and the open run inside one guarded block: GCS
    failures (``GoogleAPICallError``) are not ``OSError`` subclasses, so
    the family comes from ``newsletters.storage_errors.STORAGE_ERRORS`` or
    a cloud outage escapes the documented logged-404 behavior.

    The ``<str:name>`` route converter never matches a forward slash, so a crafted
    path cannot escape the publication's image prefix; the explicit
    validation below is defense in depth for ``.``/``..``-style names and
    stray separators.
    """
    publication = get_object_or_404(
        NewsletterPublication.objects.select_related("page"),
        pk=publication_pk,
    )
    if (
        not name
        or "/" in name
        or "\\" in name
        or name in (".", "..")
        or name.startswith(".")
    ):
        raise Http404("Unknown newsletter image.")
    if not can_access_publication(request.user, request, publication):
        return _no_store(_access_denied(request))
    if not publication.enabled and not can_manage_newsletters(
        request.user, publication
    ):
        raise Http404("This newsletter is not available.")

    stored_name = f"newsletter-images/{publication.pk}/{name}"
    storage = storages["newsletters"]
    stored_file = None
    try:
        if not storage.exists(stored_name):
            # Http404 is not in STORAGE_ERRORS, so this propagates through
            # the guarded block untouched.
            raise Http404("Unknown newsletter image.")
        stored_file = storage.open(stored_name, "rb")
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        response = FileResponse(stored_file, content_type=content_type)
    except STORAGE_ERRORS:
        # Existence check or open failed (missing bucket, GCS outage):
        # close any handle that did open, log the storage path for
        # diagnosis, but report a plain 404 so requesters see no storage
        # details.
        if stored_file is not None:
            stored_file.close()
        logger.warning(
            "Newsletter publication %s: stored image could not be read (%s).",
            publication.pk,
            stored_name,
            exc_info=True,
        )
        raise Http404("This newsletter image is unavailable.")

    response["X-Content-Type-Options"] = "nosniff"
    return _no_store(response)


@require_GET
def archive_index(request, publication_pk):
    """Full archive index: decades and years with issue counts. Link-only.

    Archive listings never embed viewers (issue #1235 revision decision).
    """
    publication = get_object_or_404(
        NewsletterPublication.objects.select_related("page"),
        pk=publication_pk,
    )
    error = _publication_gate(request, publication)
    if error is not None:
        return _no_store(error)

    return _no_store(
        render(
            request,
            "newsletters/archive_index.html",
            {"publication": publication, "decades": _decades_for(publication)},
        )
    )


@require_GET
def archive_year(request, publication_pk, year):
    """Issues published in one year, newest first. Link-only listing."""
    if not MIN_YEAR <= year <= MAX_YEAR:
        raise Http404("Unknown archive year.")
    publication = get_object_or_404(
        NewsletterPublication.objects.select_related("page"),
        pk=publication_pk,
    )
    error = _publication_gate(request, publication)
    if error is not None:
        return _no_store(error)

    issues = publication.issues.filter(
        status=NewsletterIssue.STATUS_PUBLISHED, year=year
    )
    return _no_store(
        render(
            request,
            "newsletters/archive_issues.html",
            {
                "publication": publication,
                "issues": issues,
                "archive_title": str(year),
            },
        )
    )


@require_GET
def archive_decade(request, publication_pk, decade):
    """Issues published within one decade, newest first. Link-only listing."""
    if decade % 10 != 0 or not MIN_YEAR <= decade <= MAX_YEAR:
        raise Http404("Unknown archive decade.")
    publication = get_object_or_404(
        NewsletterPublication.objects.select_related("page"),
        pk=publication_pk,
    )
    error = _publication_gate(request, publication)
    if error is not None:
        return _no_store(error)

    issues = publication.issues.filter(
        status=NewsletterIssue.STATUS_PUBLISHED,
        year__gte=decade,
        year__lt=decade + 10,
    )
    return _no_store(
        render(
            request,
            "newsletters/archive_issues.html",
            {
                "publication": publication,
                "issues": issues,
                "archive_title": f"{decade}s",
            },
        )
    )
