"""Reader-facing newsletter views (issue #1235, PR 2/5).

Every response in this module -- HTML pages, redirects, and PDF streams --
carries ``Cache-Control: private, no-store``: newsletter content is
access-controlled and can be unpublished, replaced, or have its audience
revoked at any time, so no cache (browser, proxy, or the PWA service
worker) may retain a copy. The service worker additionally bypasses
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

PDF delivery mirrors ``cms.views.document_pdf`` (GET-only, ``%PDF-`` magic
check, nosniff/SAMEORIGIN/CSP frame-ancestors headers) with the same-origin
native embed -- deliberately WITHOUT the pdf.js CORS headers that endpoint
uses -- plus the no-store policy. Direct storage URLs are never rendered,
redirected to, or embedded anywhere.
"""

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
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
from newsletters.models import NewsletterIssue, NewsletterPublication

# Model year-field bounds; archive year/decade routes validate against the
# same range so a bogus year can never produce an empty-but-valid page.
MIN_YEAR = 1900
MAX_YEAR = 2100


def _no_store(response):
    """Apply the newsletter privacy cache policy to ``response`` and return it."""
    response["Cache-Control"] = "private, no-store"
    return response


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


@require_GET
def publication_landing(request, publication_pk):
    """Landing page: intro, current issue (viewer expanded), archive links.

    The current issue is the newest published issue by the model's ordering
    (year, month, then edition order), so historical imports can never
    displace it.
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
    years = list(published.values("year").annotate(count=Count("id")).order_by("-year"))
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
                "years": years,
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
            },
        )
    )


@require_GET
def issue_pdf(request, issue_pk):
    """Stream an issue's PDF through the private storage alias.

    Mirrors ``cms.views.document_pdf``'s response policy, except:
    - no CORS headers (the viewer embed is same-origin only, unlike the
      pdf.js iframe which may be configured for a separate origin), and
    - ``Cache-Control: private, no-store`` is mandatory (issue #1235).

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
    if not issue.pdf:
        raise Http404("This newsletter issue has no PDF attached.")

    stored_name = issue.pdf.name
    if not stored_name:
        raise Http404("This newsletter issue has no PDF attached.")
    try:
        stored_file = issue.pdf.open("rb")
        # Magic-header check before trusting the attachment, mirroring
        # document_pdf: never stream a non-PDF as application/pdf.
        if stored_file.read(5) != b"%PDF-":
            stored_file.close()
            return _no_store(HttpResponseForbidden("This file is not a valid PDF."))
        stored_file.seek(0)
        response = FileResponse(
            stored_file,
            as_attachment=False,
            filename=stored_name.rsplit("/", 1)[-1],
            content_type="application/pdf",
        )
    except OSError:
        # The stored object is missing or unreadable: report a plain 404
        # rather than leaking storage details.
        raise Http404("This newsletter issue is unavailable.")

    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    response["Cache-Control"] = "private, no-store"
    return response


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

    year_counts = list(
        publication.issues.filter(status=NewsletterIssue.STATUS_PUBLISHED)
        .values("year")
        .annotate(count=Count("id"))
        .order_by("-year")
    )
    # Group years into decades newest-first without any Skyline-specific
    # hardcoding: decades are plain multiples of ten within the model's
    # year bounds.
    decades = []
    for entry in year_counts:
        decade = entry["year"] - entry["year"] % 10
        if not decades or decades[-1]["decade"] != decade:
            decades.append({"decade": decade, "years": []})
        decades[-1]["years"].append(entry)
    return _no_store(
        render(
            request,
            "newsletters/archive_index.html",
            {"publication": publication, "decades": decades},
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
