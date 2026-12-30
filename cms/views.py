"""Views for CMS pages, PDF delivery, site feedback and the contact form.

The module covers the home page and the Resources index, the catch-all
``cms_page`` view, the in-site page and home page editors (whose forms are
defined here, not in ``cms.forms``), the PDF endpoints, member feedback
and the public contact form.

Things to know before changing it:

- ``cms_page`` resolves the URL one slug at a time from the root and
  calls ``Page.can_user_access`` on each page in the chain; a refusal
  anywhere redirects to the login page. ``document_pdf`` applies the same
  walk to the document's page and its ancestors.
- ``document_pdf`` and ``external_pdf_proxy`` set the same framing
  headers and, when ``settings.PDF_VIEWER_URL`` is an absolute URL, the
  same CORS header; change them together. ``external_pdf_proxy`` serves
  only URLs that carry a valid signature from ``cms.pdf_proxy`` and pass
  ``is_proxyable_external_url``, and fetching is delegated to that module.
- ``submit_feedback`` saves a ``SiteFeedback`` row and creates a
  ``notifications.Notification`` for each active webmaster. Notification
  errors are logged and do not fail the request.
- ``contact`` runs its checks in a fixed order: form validation, the
  honeypot, the ``SiteConfiguration`` spam keywords, then Turnstile when
  enabled. Honeypot and keyword matches redirect to the success page
  without saving anything. A Turnstile failure saves nothing and
  re-renders the form, and for configuration, hostname and service
  failures also creates webmaster notifications, deduplicated for an hour
  per marker prefix; a GET while Turnstile is enabled but incompletely
  configured creates the same kind of alert. An accepted submission is
  saved, then e-mailed to the active member managers (webmasters if
  there are none) through ``utils.email.send_mail``, and a notification
  is created for each of them. Errors in that notification step are
  logged, not raised.
- The contact templates are given a projection holding only the fields in
  ``_CONTACT_PUBLIC_FIELDS`` instead of the ``SiteConfiguration``
  instance, which is loaded with its credential fields deferred.
- The strings returned by ``_turnstile_mode`` are compared literally in
  ``cms/templates/cms/contact.html``.
"""

# Generic CMS Page view for arbitrary pages and directories
import logging
import mimetypes
import posixpath
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Max
from django.forms import inlineformset_factory
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods
from tinymce.widgets import TinyMCE

from cms.forms import SiteFeedbackForm, VisitorContactForm
from cms.models import HomePageContent
from cms.pdf_proxy import (
    ExternalPdfFetchError,
    get_or_fetch_cached_pdf,
    is_proxyable_external_url,
    sign_external_pdf_url,
    verify_external_pdf_url,
)
from members.authorization import has_webmaster_compatibility_access
from members.decorators import active_member_required
from members.utils import is_active_member
from newsletters.authorization import can_manage_newsletters
from newsletters.cutover import resolve_cutover_redirect
from siteconfig.turnstile_crypto import TurnstileCredentialError, get_turnstile_secret
from utils.email_helpers import get_absolute_club_logo_url
from utils.ip_utils import get_client_ip as _get_client_ip  # Issue #1110: shared helper
from utils.turnstile import (
    DETAIL_MISSING_SECRET,
    DETAIL_MISSING_SITE_KEY,
    DETAIL_SECRET_DECRYPTION_ERROR,
    TurnstileResult,
    verify_for_site_config,
)
from utils.url_helpers import build_absolute_url, get_canonical_url

from .models import Document, Page, PageMemberPermission, PageRolePermission

# Module-level logger to avoid repeated getLogger calls
logger = logging.getLogger(__name__)


def get_role_display_names(page):
    """
    Get human-readable role names for a page's role restrictions.

    Args:
        page: A Page instance with prefetched role_permissions

    Returns:
        list: List of human-readable role names, empty if no restrictions
    """
    if not page.has_role_restrictions():
        return []

    from .models import PageRolePermission

    # Try to use prefetched data to avoid extra queries
    if (
        hasattr(page, "_prefetched_objects_cache")
        and "role_permissions" in page._prefetched_objects_cache
    ):
        role_names = [rp.role_name for rp in page.role_permissions.all()]
    else:
        # Fallback to values_list which is more efficient than fetching full objects
        role_names = list(page.role_permissions.values_list("role_name", flat=True))

    role_choices_dict = dict(PageRolePermission.ROLE_CHOICES)
    return [role_choices_dict.get(role, role.title()) for role in role_names]


def get_accessible_top_level_pages(user, request=None):
    """
    Get accessible top-level CMS pages for a user with optimized queries.

    Args:
        user: The user to check access for
        request: Optional HttpRequest object (needed for kiosk session detection)

    Returns:
        list: List of page dictionaries with metadata
    """
    from django.db.models import Count

    from .models import Page

    # Use annotate to compute counts in a single query, avoiding N+1 queries
    # IMPORTANT: Use distinct=True to prevent Cartesian product when counting multiple relations
    top_pages_qs = (
        Page.objects.filter(parent__isnull=True)
        .prefetch_related("role_permissions")
        .annotate(
            doc_count=Count("documents", distinct=True),
            child_count=Count("children", distinct=True),
        )
        .order_by("title")
    )

    pages = []
    for p in top_pages_qs:
        # Use the page's built-in access control method
        can_view = p.can_user_access(user, request)

        # Only include pages the user can access
        if not can_view:
            continue

        # Get role information for display (avoiding template database queries)
        required_roles = get_role_display_names(p) if not p.is_public else []

        pages.append(
            {
                "page": p,
                # Use annotated counts to avoid N+1 queries
                "doc_count": getattr(p, "doc_count", 0) + getattr(p, "child_count", 0),
                "is_public": p.is_public,
                "can_view": can_view,
                "has_role_restrictions": p.has_role_restrictions(),
                "required_roles": required_roles,
            }
        )

    return pages


def cms_page(request, **kwargs):
    # Accepts 'path' kwarg: slash-separated slugs (e.g. "parent/child/grandchild")
    # Supports up to MAX_CMS_DEPTH levels of nesting (Issue #596)
    debug_logger = logging.getLogger("cms.debug")
    path_str = kwargs.get("path", "")
    # Newsletter cutover (issue #1235, PR 5): slugs listed in
    # NEWSLETTER_CUTOVER_REDIRECTS 302 to the newsletter app once the import
    # is validated. Unmapped slugs, malformed entries, missing/disabled
    # publications, and requesters the legacy page's own access rules keep
    # out all fall through to the legacy page below -- the rollback and
    # privacy paths -- so this hook can never take a legacy page offline by
    # accident or widen a legacy restriction.
    cutover_redirect = resolve_cutover_redirect(path_str, request)
    if cutover_redirect is not None:
        return cutover_redirect
    slugs = [s for s in path_str.split("/") if s]
    debug_logger.debug(f"cms_page: slugs={slugs}")
    if not slugs:
        debug_logger.debug("cms_page: No slugs, redirecting to cms:resources")
        return redirect("cms:resources")
    parent = None
    page = None
    parent_chain = []  # Track parent chain during traversal to avoid N+1 queries
    for slug in slugs:
        debug_logger.debug(
            f"cms_page: Looking for Page with slug='{slug}' and parent={parent}"
        )
        # Prefetch role_permissions to avoid N+1 queries
        page = get_object_or_404(
            Page.objects.prefetch_related("role_permissions"),
            slug=slug,
            parent=parent,
        )
        parent_chain.append(page)  # Build chain for later access control check
        parent = page
    debug_logger.debug(f"cms_page: Found page {page}")
    # page is now the deepest resolved page
    # Access control: check if user can access this page based on role restrictions
    assert page is not None

    # Check parent chain for access restrictions (security improvement)
    # If any ancestor page is private/restricted, user must have access to ALL ancestors
    # This prevents "public pages hidden under private parents" from being accessible
    # via direct links/bookmarks while appearing invisible in navigation
    # Using parent_chain built during traversal to avoid N+1 queries (up to 10 levels)
    for ancestor in parent_chain:
        if not ancestor.can_user_access(request.user, request):
            # User blocked by this page or an ancestor - deny access
            return redirect_to_login(
                request.get_full_path(), login_url=settings.LOGIN_URL
            )
    # Build subpage metadata (doc counts and last-updated timestamps) to
    # avoid doing this in the template and to prevent N+1 queries.
    # Annotate children with document counts and latest upload to avoid N+1
    # Also prefetch role permissions to avoid N+1 queries in template
    subpages = []
    children = (
        page.children.annotate(
            doc_count=Count("documents"), doc_max=Max("documents__updated_at")
        )
        .prefetch_related("role_permissions")
        .order_by("title")
    )
    for child in children:
        # Skip pages the user cannot access (security filtering)
        if not child.can_user_access(request.user, request):
            continue

        # last updated is the later of the page's updated_at and latest document update
        last_updated = child.updated_at
        if getattr(child, "doc_max", None) and child.doc_max > last_updated:
            last_updated = child.doc_max

        # Get role information for display (avoiding template database queries)
        required_roles = get_role_display_names(child) if not child.is_public else []

        subpages.append(
            {
                "page": child,
                "doc_count": getattr(child, "doc_count", 0),
                "last_updated": last_updated,
                "has_role_restrictions": child.has_role_restrictions(),
                "required_roles": required_roles,
            }
        )

    # Build breadcrumbs: Resources -> (parents...) -> current page
    breadcrumbs = []
    # Top-level 'Resources' link
    try:
        resources_url = reverse("cms:resources")
    except Exception:
        resources_url = "/cms/"
    breadcrumbs.append({"title": "Resources", "url": resources_url})

    # Walk parent chain from root down to immediate parent
    parents = []
    p = page.parent
    while p:
        parents.append(p)
        p = p.parent
    parents.reverse()
    for par in parents:
        breadcrumbs.append({"title": par.title, "url": par.get_absolute_url()})

    # Load only rendered documents (PDFs) to avoid materializing non-PDF rows.
    pdf_documents = list(
        page.documents.filter(file__iendswith=".pdf").select_related("uploaded_by")
    )
    has_documents = bool(pdf_documents)

    # Precomputed wiring for the shared cms/includes/pdf_viewer.html template.
    # Container IDs are built here because Django templates cannot
    # concatenate strings inside an {% include %} tag.
    document_viewers = [
        {
            "doc": doc,
            "pdf_url": reverse("cms:document_pdf", args=[doc.pk]),
            "container_id": f"pdfContainer{index}",
        }
        for index, doc in enumerate(pdf_documents, start=1)
    ]

    # Get role information for the current page (avoiding template database queries)
    # role_permissions are already prefetched from the page traversal loop
    page_required_roles = get_role_display_names(page) if not page.is_public else []

    # Check if user can create subpages under this page (Issue #596)
    can_create_subpage = can_create_in_directory(request.user, page)
    can_edit = can_edit_page(request.user, page)

    context = {
        "page": page,
        "subpages": subpages,
        "breadcrumbs": breadcrumbs,
        "has_documents": has_documents,
        # Only the precomputed document_viewers wiring is passed: templates
        # consume that list, never the raw pdf_documents queryset.
        "document_viewers": document_viewers,
        "page_has_role_restrictions": page.has_role_restrictions(),
        "page_required_roles": page_required_roles,
        "can_edit_page": can_edit,
        "role_preview_edit_diagnostic": (
            getattr(request, "role_preview", None) is not None,
            can_edit,
        ),
        "can_create_subpage": can_create_subpage,
    }

    return render(
        request,
        "cms/page.html",
        context,
    )


@require_http_methods(["GET"])
def document_pdf(request, document_id):
    """Serve a CMS document with a fixed PDF response policy for inline embeds."""
    document = get_object_or_404(
        Document.objects.select_related("page"),
        pk=document_id,
    )
    if not document.is_pdf or not document.file:
        return HttpResponseForbidden("This document is not available as a PDF.")

    page_chain = []
    page = document.page
    while page is not None:
        page_chain.append(page)
        page = page.parent
    for ancestor in reversed(page_chain):
        if not ancestor.can_user_access(request.user, request):
            return redirect_to_login(
                request.get_full_path(), login_url=settings.LOGIN_URL
            )

    # Bind the name up front and guard against None (Pylance: FieldFile.name is
    # str | None). document.is_pdf guarantees a non-empty ".pdf" name, but Pylance
    # cannot see through that property, so narrow it explicitly here.
    filename = document.file.name
    if not filename:
        return HttpResponseForbidden("This document is not available as a PDF.")

    try:
        stored_file = document.file.open("rb")
        if stored_file.read(5) != b"%PDF-":
            stored_file.close()
            return HttpResponseForbidden("This document is not a valid PDF.")
        stored_file.seek(0)
        response = FileResponse(
            stored_file,
            as_attachment=False,
            filename=filename.rsplit("/", 1)[-1],
            content_type="application/pdf",
        )
    except OSError:
        return HttpResponseForbidden("The requested document is unavailable.")

    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    viewer_origin = urlparse(settings.PDF_VIEWER_URL)
    if viewer_origin.scheme and viewer_origin.netloc:
        response["Access-Control-Allow-Origin"] = (
            viewer_origin.scheme + "://" + viewer_origin.netloc
        )
        response["Vary"] = "Origin"
    return response


@require_http_methods(["GET"])
def pdf_viewer_asset(request, asset_path):
    """Serve only the bundled same-origin PDF.js viewer assets."""
    normalized_path = posixpath.normpath(asset_path)
    allowed = normalized_path.startswith(("pdfjs-viewer/", "vendor/pdfjs/"))
    if not allowed or normalized_path.startswith("../") or normalized_path == ".":
        raise Http404

    file_path = settings.BASE_DIR / "static" / normalized_path
    if not file_path.is_file():
        raise Http404

    content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    response = FileResponse(file_path.open("rb"), content_type=content_type)
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    if normalized_path == "pdfjs-viewer/viewer.html":
        response[
            "Content-Security-Policy"
        ] += "; sandbox allow-scripts allow-same-origin allow-downloads allow-modals"
    return response


@require_http_methods(["GET"])
def external_pdf_proxy(request):
    """Serve an allowlisted, cached external PDF with the document_pdf response policy."""
    url = request.GET.get("url", "").strip()
    signature = request.GET.get("signature", "")
    if (
        not url
        or not verify_external_pdf_url(url, signature)
        or not is_proxyable_external_url(url)
    ):
        return HttpResponseForbidden("This URL is not an allowed external PDF source.")

    try:
        cached = get_or_fetch_cached_pdf(url)
    except ExternalPdfFetchError:
        return HttpResponseForbidden("This PDF could not be fetched or validated.")

    try:
        stored_file = cached.file.open("rb")
    except OSError:
        return HttpResponseForbidden("The requested document is unavailable.")

    response = FileResponse(
        stored_file,
        as_attachment=False,
        filename=(cached.file.name or "external.pdf").rsplit("/", 1)[-1],
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    viewer_origin = urlparse(settings.PDF_VIEWER_URL)
    if viewer_origin.scheme and viewer_origin.netloc:
        response["Access-Control-Allow-Origin"] = (
            viewer_origin.scheme + "://" + viewer_origin.netloc
        )
        response["Vary"] = "Origin"
    return response


@login_required
@require_http_methods(["GET"])
def sign_external_pdf(request):
    """Sign an allowed external PDF target for an authenticated CMS editor."""
    if not has_webmaster_compatibility_access(request.user):
        return HttpResponseForbidden("CMS webmaster permission is required.")
    url = request.GET.get("url", "").strip()
    if not is_proxyable_external_url(url):
        return HttpResponseForbidden("This URL is not an allowed external PDF source.")
    signature = sign_external_pdf_url(url)
    return JsonResponse({"url": url, "signature": signature})


def homepage(request):
    """
    Homepage view for root URL ("/") only.
    Shows HomePageContent based on user authentication status.
    """
    user = request.user

    # Try to render legacy HomePageContent for the appropriate audience
    page = None
    from members.utils import is_kiosk_session

    kiosk_mode = is_kiosk_session(request)
    public_override = request.GET.get("view") == "public"

    # Allow authenticated, non-kiosk users to explicitly view the public homepage.
    if user.is_authenticated and public_override and not kiosk_mode:
        page = HomePageContent.objects.filter(audience="public", slug="home").first()

    if page is None:
        # Show member content if: authenticated + (kiosk session OR active membership)
        if user.is_authenticated and (
            kiosk_mode or user.is_superuser or is_active_member(user)
        ):
            page = HomePageContent.objects.filter(
                audience="member", slug="member-home"
            ).first()
        else:
            page = HomePageContent.objects.filter(
                audience="public", slug="home"
            ).first()

    if page:
        # Homepage editing is webmaster-only
        can_edit_homepage = user.is_authenticated and (
            has_webmaster_compatibility_access(user)
        )
        return render(
            request,
            "cms/homepage.html",
            {"page": page, "can_edit_page": can_edit_homepage},
        )

    # Fallback: show CMS index of top-level pages using optimized helper function
    pages = get_accessible_top_level_pages(request.user, request)
    return render(request, "cms/index.html", {"pages": pages})


def cms_resources_index(request):
    """
    CMS Resources index view for /cms/ path.
    Always shows the navigable directory index of CMS pages/resources.
    """
    # Use helper function to get accessible pages with optimized queries
    pages = get_accessible_top_level_pages(request.user, request)
    return render(
        request,
        "cms/index.html",
        {
            "pages": pages,
            # Top-level creation
            "can_create_page": can_create_in_directory(request.user, None),
        },
    )


# Site Feedback Views for Issue #117


def _validate_referring_url(url, request):
    """
    Validate that a referring URL is safe (relative or same-host).
    Prevents XSS and open redirect vulnerabilities.
    """
    if not url:
        return ""
    # Only allow relative URLs or URLs pointing to the same host
    if url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=False
    ):
        return url
    return ""


@active_member_required
def submit_feedback(request):
    """
    View for submitting site feedback.
    Captures referring URL and notifies webmasters.
    """
    if request.method == "POST":
        form = SiteFeedbackForm(request.POST)
        # Get referring URL from hidden form field (preserved from initial GET)
        # Validate to prevent XSS and open redirect attacks
        raw_url = request.POST.get("referring_url", "")
        referring_url = _validate_referring_url(raw_url, request)
        if form.is_valid():
            feedback = form.save(commit=False)
            feedback.user = request.user
            feedback.referring_url = referring_url
            feedback.save()

            # Send notification to webmasters
            _notify_webmasters_of_feedback(feedback)

            messages.success(
                request,
                "Thank you for your feedback! Webmasters have been notified and will respond soon.",
            )
            return redirect("cms:feedback_success")
    else:
        form = SiteFeedbackForm()
        # Capture referring URL on initial GET request
        # Validate to prevent XSS and open redirect attacks
        raw_url = request.GET.get("from", request.headers.get("referer", ""))
        referring_url = _validate_referring_url(raw_url, request)

    return render(
        request,
        "cms/feedback_form.html",
        {
            "form": form,
            "referring_url": referring_url,
        },
    )


@active_member_required
def feedback_success(request):
    """Simple success page after feedback submission."""
    return render(request, "cms/feedback_success.html")


def _notify_webmasters_of_feedback(feedback):
    """
    Send notifications to all webmasters about new feedback.
    """
    try:
        from members.models import Member
        from notifications.models import Notification

        webmasters = Member.objects.filter(webmaster=True, is_active=True)

        for webmaster in webmasters:
            try:
                notification_message = (
                    f"New site feedback from {feedback.user.full_display_name}: "
                    f"{feedback.get_feedback_type_display()} - {feedback.subject}"
                )

                # Link to admin interface for feedback management
                notification_url = f"/admin/cms/sitefeedback/{feedback.pk}/change/"

                Notification.objects.create(
                    user=webmaster, message=notification_message, url=notification_url
                )
            except Exception as e:
                # Log but don't fail - feedback submission should still work
                logger.error(f"Failed to notify webmaster {webmaster}: {e}")

    except ImportError:
        # Notifications app not available
        pass
    except Exception as e:
        # Log but don't fail
        logger.error(f"Failed to notify webmasters of feedback: {e}")


# Visitor Contact Views for Issue #70

# Optional Cloudflare Turnstile spam protection (issue #1099). The stable
# marker prefixes let the dedup cooldown below recognize alert notifications.
# Configuration and service alerts use separate markers so an outage neither
# mingles with nor mutes configuration alerts (each dedups on its own).
TURNSTILE_ALERT_MARKER = "[Turnstile configuration]"
TURNSTILE_SERVICE_ALERT_MARKER = "[Turnstile service]"
TURNSTILE_ALERT_COOLDOWN = timedelta(hours=1)

# Outcomes that indicate a verification service failure (Cloudflare outage or
# network problem) rather than a visitor or configuration fault.
_TURNSTILE_SERVICE_FAILURE_OUTCOMES = frozenset(
    {"service-error", "timeout", "invalid-response"}
)


def _turnstile_mode(site_config):
    """Single source of truth for the contact form's Turnstile state.

    - ``"off"`` -- disabled (or no config at all): no widget, no Cloudflare
      calls, today's exact behavior.
    - ``"ready"`` -- enabled with both site key and secret present: render
      the widget and verify submissions server-side.
    - ``"misconfigured"`` -- enabled but a key is missing: the widget/script
      is never rendered and submissions are blocked (fail closed).

    The returned strings are a two-sided contract with
    cms/templates/cms/contact.html, which compares ``turnstile_mode`` against
    these literals directly; cms/tests/test_contact_turnstile.py pins all
    three states.
    """
    if not site_config or not site_config.turnstile_contact_enabled:
        return "off"
    if (
        site_config.turnstile_site_key_configured
        and site_config.turnstile_secret_configured
    ):
        return "ready"
    return "misconfigured"


_TURNSTILE_RETRY_MESSAGES = {
    "invalid-token": ("We couldn't complete the spam verification. Please try again."),
    "expired-or-duplicate": (
        "Your spam verification expired. Please complete it again and send "
        "your message."
    ),
}
_TURNSTILE_UNAVAILABLE_MESSAGE = (
    "The contact form's spam verification is temporarily unavailable. "
    "Please try again later."
)


def _turnstile_visitor_message(result):
    """Visitor-facing message for a non-success Turnstile outcome.

    Ordinary verification failures get retry/re-verify wording; anything an
    administrator must fix (timeouts, service errors, configuration errors,
    hostname mismatches) gets the generic "temporarily unavailable" message --
    internal detail never goes to the visitor.
    """
    return _TURNSTILE_RETRY_MESSAGES.get(result.outcome, _TURNSTILE_UNAVAILABLE_MESSAGE)


def _turnstile_misconfiguration_reason(site_config):
    """Administrator-facing description of an incomplete Turnstile setup."""
    missing = []
    if not site_config.turnstile_site_key_configured:
        missing.append("site key")
    if not site_config.turnstile_secret_configured:
        missing.append("secret key")
    missing_text = (
        " and ".join(missing) if missing else "an unknown configuration problem"
    )
    return (
        f"Contact form Turnstile is enabled but not fully configured "
        f"(missing: {missing_text}). Contact form submissions are being "
        f"blocked until an administrator fixes the configuration."
    )


def _turnstile_configuration_failure_reason(result, site_config):
    """Administrator-facing description of a runtime configuration failure."""
    # Branch on the module's exported detail markers (cross-module protocol).
    if result.detail == DETAIL_MISSING_SECRET:
        problem = "the secret key is missing from SiteConfiguration"
    elif result.detail == DETAIL_SECRET_DECRYPTION_ERROR:
        problem = (
            "the stored secret could not be decrypted "
            "(check the deployment encryption key)"
        )
    elif result.detail == DETAIL_MISSING_SITE_KEY:
        problem = "the site key is missing in SiteConfiguration"
    else:
        codes = ", ".join(result.error_codes) or "unknown error"
        problem = (
            "Cloudflare rejected the configured credentials " f"(error code: {codes})"
        )
    return (
        f"Contact form Turnstile is enabled but verification failed: "
        f"{problem}. Contact form submissions are being blocked until an "
        f"administrator fixes the configuration."
    )


def _turnstile_service_failure_reason(result):
    """Administrator-facing description of a verification service failure."""
    codes = ", ".join(result.error_codes) or "no Cloudflare error codes"
    return (
        f"Contact form Turnstile verification is failing ({result.outcome}: "
        f"{codes}). This usually means a Cloudflare outage or a network "
        f"problem; submissions are being blocked until verification can "
        f"succeed again."
    )


def _turnstile_hostname_mismatch_reason(result):
    """Administrator-facing description of a hostname-mismatch rejection.

    The rejected hostname is the normalized value Cloudflare returned for a
    *verified* token (validated by ``utils.turnstile`` before it reaches here)
    -- a hostname, not credential material, and safe to include so the
    administrator knows exactly which host to allow.
    """
    hostname = result.hostname or "an unknown hostname"
    return (
        f"Contact form Turnstile verified the visitor's token, but the "
        f"hostname it was issued for ({hostname}) is not among this site's "
        f"permitted hostnames, so submissions are being blocked. Add it to "
        f"turnstile_allowed_hostnames in SiteConfiguration and to the "
        f"Cloudflare widget's hostnames to restore submissions."
    )


def _alert_webmasters_of_turnstile_problem(
    reason, *, site_config, marker=TURNSTILE_ALERT_MARKER
):
    """Alert webmaster-role users that Turnstile is enabled but broken.

    Deduplicated against the Notification table using the stable marker
    prefix and a 1-hour cooldown, regardless of read/dismissed state, so a
    read alert does not re-arm the window. Service-failure alerts pass
    ``TURNSTILE_SERVICE_ALERT_MARKER`` so they dedup independently of
    configuration alerts. The check-then-create runs inside one short
    transaction that locks the tenant's config row first, so concurrent
    failures cannot double-insert. The Cloudflare network call always
    happens BEFORE this helper -- no network I/O inside the transaction. No
    per-recipient try/except: a single failure rolls the whole transaction
    back (no partial alerts).

    Double-checked locking: a cheap cooldown pre-check before the transaction
    lets the common "already alerted" case return without ever contending
    for the config-row lock; the authoritative check still re-runs inside
    the transaction.

    When the tenant has no active webmaster users there is nothing to dedup
    against and nothing to create, so the helper returns before opening the
    transaction: repeated failures must not serialize on the config-row lock
    just to discover the recipient list is empty.

    Never raises: a notification failure is logged and must not turn the
    visitor's retry page into a 500.
    """
    try:
        from members.models import Member
        from notifications.models import Notification
        from siteconfig.models import SiteConfiguration

        cooldown_start = timezone.now() - TURNSTILE_ALERT_COOLDOWN
        # Cheap pre-check first: when an alert for this marker is already
        # inside the cooldown window, skip the config-row lock entirely.
        if Notification.objects.filter(
            message__startswith=marker, created_at__gte=cooldown_start
        ).exists():
            return
        webmasters = list(Member.objects.filter(webmaster=True, is_active=True))
        if not webmasters:
            return
        with transaction.atomic():
            # Serialize concurrent alerts for this tenant. (SQLite treats
            # select_for_update as a no-op, which is harmless there.)
            SiteConfiguration.objects.select_for_update().only("pk").get(
                pk=site_config.pk
            )

            # Authoritative re-check: another alert may have landed between
            # the pre-check and acquiring the row lock.
            already_alerted = Notification.objects.filter(
                message__startswith=marker,
                created_at__gte=cooldown_start,
            ).exists()
            if already_alerted:
                return

            message = f"{marker} {reason}"
            admin_url = f"/admin/siteconfig/siteconfiguration/{site_config.pk}/change/"
            for webmaster in webmasters:
                Notification.objects.create(
                    user=webmaster, message=message, url=admin_url
                )
    except Exception:
        logger.exception("Failed to alert webmasters about a Turnstile problem")


# Only these public fields may cross into the contact templates.  In
# particular, never pass the SiteConfiguration model itself to a public
# template now that it contains encrypted credential material.
_CONTACT_PUBLIC_FIELDS = (
    "club_name",
    "contact_welcome_text",
    "contact_response_info",
    "club_address_line1",
    "club_address_line2",
    "club_city",
    "club_state",
    "club_zip_code",
    "club_country",
    "club_phone",
    "operations_info",
)


def _contact_public_projection(site_config):
    """Return an attribute-compatible projection containing public fields only."""
    if site_config is None:
        return None
    return SimpleNamespace(
        **{field: getattr(site_config, field) for field in _CONTACT_PUBLIC_FIELDS}
    )


def contact(request):
    """
    Public contact form for visitors to reach the club.
    No authentication required - this replaces exposing welcome@skylinesoaring.org

    Includes honeypot spam prevention (Issue #590) - if honeypot field is filled,
    we silently redirect to success page without saving, so bot thinks it worked.

    Optional Cloudflare Turnstile check (issue #1099): when the tenant enables
    it, submissions are verified server-side before anything is saved. The
    local spam checks (honeypot, keywords) run first so known spam never
    triggers a Cloudflare call.
    """
    # Get site configuration for club-specific information and spam filtering
    from siteconfig.models import SiteConfiguration

    site_config = SiteConfiguration.objects.defer(
        "webcam_snapshot_url", "turnstile_secret_encrypted"
    ).first()
    turnstile_mode = _turnstile_mode(site_config)

    if request.method == "POST":
        form = VisitorContactForm(request.POST)
        if form.is_valid():
            # Check honeypot - if triggered, silently redirect without saving
            if form.is_honeypot_triggered():
                # Don't save, don't notify, but redirect to success so bot thinks it worked
                return redirect("contact_success")

            contact_submission = form.save(commit=False)

            # Capture IP address for spam prevention
            contact_submission.ip_address = _get_client_ip(request)

            # Silently discard submissions that match configured spam keywords
            # so bots cannot infer filtering behavior.
            if _is_spam_contact_submission(contact_submission, site_config):
                log_safe_subject = (
                    contact_submission.subject.replace("\r", " ").replace("\n", " ")
                )[:120]
                logger.warning(
                    "Contact form spam keyword match. Email: %s, Subject: %s",
                    contact_submission.email,
                    log_safe_subject,
                )
                return redirect("contact_success")

            # In "off" mode there is nothing to verify and the submission
            # proceeds exactly as before. Otherwise fail closed: anything
            # other than a verified success blocks the submission. In
            # "misconfigured" mode verification makes no network call (a
            # missing key short-circuits to configuration-error), so no
            # silent bypass is possible.
            turnstile_ok = site_config is None or turnstile_mode == "off"
            if site_config is not None and turnstile_mode != "off":
                if not site_config.turnstile_site_key_configured:
                    # Check the public key before touching credential material.
                    # Otherwise a missing site key can be masked by a decryption
                    # failure (or cause unnecessary decryption work).
                    result = TurnstileResult(
                        outcome="configuration-error",
                        detail=DETAIL_MISSING_SITE_KEY,
                    )
                else:
                    try:
                        # Decrypt only after the enabled-path checks above.  The
                        # plaintext is a transient argument to the verification
                        # helper and is never put in context, cache, or logs.
                        secret = get_turnstile_secret(site_config)
                    except TurnstileCredentialError:
                        # Do not chain or log the underlying exception:
                        # cryptographic errors can contain key or ciphertext material.
                        result = TurnstileResult(
                            outcome="configuration-error",
                            detail=DETAIL_SECRET_DECRYPTION_ERROR,
                        )
                    else:
                        result = verify_for_site_config(
                            request.POST.get("cf-turnstile-response", ""),
                            site_config,
                            secret=secret,
                            remote_ip=contact_submission.ip_address,
                            timeout=getattr(settings, "TURNSTILE_VERIFY_TIMEOUT", None),
                        )
                turnstile_ok = result.ok
                if not result.ok:
                    # Log the diagnostic category only - never the token or
                    # the visitor's message contents. Credential problems
                    # are logged at ERROR: they block every submission
                    # until an administrator fixes the deployment.
                    if result.outcome == "configuration-error":
                        logger.error(
                            "Contact form submission rejected by Turnstile: category=%s",
                            result.outcome,
                        )
                        _alert_webmasters_of_turnstile_problem(
                            _turnstile_configuration_failure_reason(
                                result, site_config
                            ),
                            site_config=site_config,
                        )
                    elif result.outcome == "hostname-mismatch":
                        # The visitor's token verified, but the hostname it
                        # was issued for is not among this site's permitted
                        # hostnames -- an administrative misconfiguration
                        # (e.g. a www alias added to the widget but not to
                        # SiteConfiguration), not a Cloudflare outage. Alert
                        # under the configuration marker, deduplicated
                        # independently of service alerts.
                        logger.warning(
                            "Contact form submission rejected by Turnstile: category=%s",
                            result.outcome,
                        )
                        _alert_webmasters_of_turnstile_problem(
                            _turnstile_hostname_mismatch_reason(result),
                            site_config=site_config,
                        )
                    elif result.outcome in _TURNSTILE_SERVICE_FAILURE_OUTCOMES:
                        # A service failure (Cloudflare outage or network
                        # problem) blocks submissions like any other outcome,
                        # so webmasters get an alert too -- under the service
                        # marker, deduplicated independently of
                        # configuration alerts.
                        logger.warning(
                            "Contact form submission rejected by Turnstile: category=%s",
                            result.outcome,
                        )
                        _alert_webmasters_of_turnstile_problem(
                            _turnstile_service_failure_reason(result),
                            site_config=site_config,
                            marker=TURNSTILE_SERVICE_ALERT_MARKER,
                        )
                    else:
                        logger.warning(
                            "Contact form submission rejected by Turnstile: category=%s",
                            result.outcome,
                        )
                    # No row, no email, no notification: re-render the form
                    # bound to the POST data so the visitor's input survives.
                    form.add_error(None, _turnstile_visitor_message(result))

            if turnstile_ok:
                contact_submission.save()

                # Send notification to member managers
                _notify_member_managers_of_contact(contact_submission)

                messages.success(
                    request,
                    "Thank you for contacting us! We'll get back to you soon.",
                )
                return redirect("contact_success")
    else:
        form = VisitorContactForm()
        if turnstile_mode == "misconfigured":
            # Operational alert (deduplicated); the template shows visitors a
            # generic "temporarily unavailable" notice without the detail.
            logger.error(
                "Contact form Turnstile misconfigured: %s",
                _turnstile_misconfiguration_reason(site_config),
            )
            _alert_webmasters_of_turnstile_problem(
                _turnstile_misconfiguration_reason(site_config),
                site_config=site_config,
            )

    context = {
        "form": form,
        "site_config": _contact_public_projection(site_config),
        "page_title": f'Contact {site_config.club_name if site_config else "Our Club"}',
        "turnstile_mode": turnstile_mode,
    }
    # _turnstile_mode() only returns "ready" for an existing site_config; the
    # extra guard is for the type checker.
    if turnstile_mode == "ready" and site_config is not None:
        # The site key is public by design (it renders the widget). The
        # secret never enters the template context.
        context["turnstile_site_key"] = site_config.turnstile_site_key

    return render(request, "cms/contact.html", context)


def contact_success(request):
    """Success page after visitor contact form submission."""
    # Get site configuration for club-specific information
    from siteconfig.models import SiteConfiguration

    site_config = SiteConfiguration.objects.defer(
        "webcam_snapshot_url", "turnstile_secret_encrypted"
    ).first()

    return render(
        request,
        "cms/contact_success.html",
        {
            "page_title": "Message Sent Successfully",
            "site_config": _contact_public_projection(site_config),
        },
    )


def _is_spam_contact_submission(contact_submission, site_config):
    """Check if subject or message matches configured spam keywords."""
    if not site_config:
        return False

    spam_keywords = site_config.get_contact_spam_keywords_list()
    if not spam_keywords:
        return False

    subject = (contact_submission.subject or "").lower()
    message = (contact_submission.message or "").lower()

    return any(keyword in subject or keyword in message for keyword in spam_keywords)


def _notify_member_managers_of_contact(contact_submission):
    """
    Send notifications to member managers about new visitor contact.
    This replaces sending emails to the spam-prone welcome@skylinesoaring.org
    """
    try:
        from members.models import Member
        from siteconfig.models import SiteConfiguration
        from utils.email import send_mail

        # Get site configuration for domain info without loading credential
        # material into this email-rendering path.
        site_config = SiteConfiguration.objects.defer(
            "webcam_snapshot_url", "turnstile_secret_encrypted"
        ).first()

        # Get all member managers
        member_managers = Member.objects.filter(member_manager=True, is_active=True)

        if not member_managers.exists():
            # Fallback to webmasters if no member managers
            member_managers = Member.objects.filter(webmaster=True, is_active=True)

        # Prepare email content with proper escaping to prevent email injection
        # Strip newlines and control characters from subject to prevent header injection
        safe_subject = "".join(
            char
            for char in contact_submission.subject
            if char.isprintable() and char not in "\r\n"
        )
        subject = f"New Visitor Contact: {safe_subject[:100]}"  # Limit subject length

        # Sanitize all user input in email body
        safe_name = contact_submission.name.replace("\r", "").replace("\n", " ")
        safe_email = contact_submission.email.replace("\r", "").replace("\n", " ")
        safe_phone = (
            (contact_submission.phone or "Not provided")
            .replace("\r", "")
            .replace("\n", " ")
        )

        # Build URLs using canonical base to avoid redundant DB queries.
        # Pass the already-fetched config so the helper does not re-query the
        # full row (which would also select the credential column).
        site_url = get_canonical_url(config=site_config)
        admin_url = build_absolute_url(
            f"/admin/cms/visitorcontact/{contact_submission.pk}/change/",
            canonical=site_url,
        )

        context = {
            "contact": contact_submission,
            "submitted_at": contact_submission.submitted_at.strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "admin_url": admin_url,
            "club_name": site_config.club_name if site_config else "Club",
            "club_logo_url": get_absolute_club_logo_url(site_config),
            "site_url": site_url,
        }

        # Render HTML and plain text templates
        html_message = render_to_string("cms/emails/visitor_contact.html", context)
        text_message = render_to_string("cms/emails/visitor_contact.txt", context)

        # Send email to each member manager
        recipient_emails = [
            manager.email for manager in member_managers if manager.email
        ]

        if recipient_emails:
            send_mail(
                subject=subject,
                message=text_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=recipient_emails,
                html_message=html_message,
                fail_silently=False,  # We want to know if email fails
            )

        # Also create notifications in the system if available
        try:
            from notifications.models import Notification

            for manager in member_managers:
                notification_message = (
                    f"New visitor contact from {contact_submission.name}: "
                    f"{contact_submission.subject}"
                )

                notification_url = (
                    f"/admin/cms/visitorcontact/{contact_submission.pk}/change/"
                )

                Notification.objects.create(
                    user=manager,
                    message=notification_message,
                    url=notification_url,
                    contact_submission=contact_submission,
                )
        except ImportError:
            # Notifications app not available
            pass
        except Exception as e:
            # Log but don't fail
            logger.error(f"Failed to create notifications for visitor contact: {e}")

    except Exception as e:
        # Log the error but don't fail the contact submission
        logger.error(f"Failed to notify member managers of visitor contact: {e}")


# CMS Edit Forms and Views


class CmsPageForm(forms.ModelForm):
    """Form for editing CMS pages with enhanced TinyMCE."""

    class Meta:
        model = Page
        fields = ["title", "slug", "parent", "content", "is_public", "banner_image"]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control form-control-lg"}),
            "slug": forms.TextInput(attrs={"class": "form-control"}),
            "parent": forms.Select(attrs={"class": "form-select"}),
            "content": TinyMCE(attrs={"class": "tinymce-enhanced"}),
            "is_public": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class HomePageContentForm(forms.ModelForm):
    """Form for editing homepage content with enhanced TinyMCE."""

    class Meta:
        model = HomePageContent
        fields = ["title", "slug", "audience", "content"]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control form-control-lg"}),
            "slug": forms.TextInput(attrs={"class": "form-control"}),
            "audience": forms.Select(attrs={"class": "form-select"}),
            "content": TinyMCE(attrs={"class": "tinymce-enhanced"}),
        }


class DocumentForm(forms.ModelForm):
    """Form for uploading documents to CMS pages."""

    class Meta:
        model = Document
        fields = ["file", "title"]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Optional: Enter a title for this file",
                }
            )
        }


# Create formset for managing multiple documents
DocumentFormSet = inlineformset_factory(
    Page,
    Document,
    form=DocumentForm,
    fields=["file", "title"],
    extra=1,
    can_delete=True,
)


def can_edit_page(user, page):
    """
    Check if user can edit a specific CMS page.

    Edit permissions are granted to:
    1. Superusers and webmasters (can edit everything)
    2. Members with explicit PageMemberPermission (for any page, public or private)
    3. Officers (directors, secretaries) with the appropriate roles, for both public
       and private pages (via Page.can_user_edit)

    Note: is_public controls VIEW access, not EDIT access. Members and officers assigned
    via PageMemberPermission or role-based rules can edit public pages while they remain
    publicly viewable. This was fixed in Issue #549 to allow content editors for public
    documentation.
    """
    if user is None or not user.is_authenticated:
        return False

    # Webmaster override - can edit everything
    if has_webmaster_compatibility_access(user):
        return True

    # Check EDIT permissions (includes member permissions for both public and private pages)
    return page.can_user_edit(user)


def can_create_in_directory(user, parent_page=None):
    """
    Check if user can create pages in a directory (uses parent page EDIT permissions).

    Note: Members with EDIT permission on a public parent page can create child pages
    under it. The is_public flag controls VIEW access, not EDIT/create access.
    """
    if user is None or not user.is_authenticated:
        return False

    # Webmaster can create anywhere
    if has_webmaster_compatibility_access(user):
        return True

    # If no parent (top-level), only webmaster can create
    if not parent_page:
        return False

    # User needs EDIT permission on parent to create children
    # This checks member permissions for both public and private pages
    return parent_page.can_user_edit(user)


@active_member_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def edit_cms_page(request, page_id):
    """Edit a CMS page with full TinyMCE functionality."""
    page = get_object_or_404(Page, id=page_id)

    # Check page-specific edit permissions
    if not can_edit_page(request.user, page):
        return HttpResponseForbidden("You don't have permission to edit this page.")

    if request.method == "POST":
        form = CmsPageForm(request.POST, request.FILES, instance=page)
        formset = DocumentFormSet(request.POST, request.FILES, instance=page)

        if form.is_valid() and formset.is_valid():
            form.save()

            # Save documents with uploaded_by field
            documents = formset.save(commit=False)
            for document in documents:
                if not document.uploaded_by:
                    document.uploaded_by = request.user
                document.save()

            # Handle deletions
            for document in formset.deleted_objects:
                document.delete()

            # Finalize formset state (commit all changes)

            messages.success(request, f'Page "{page.title}" updated successfully!')
            return redirect(page.get_absolute_url())
    else:
        form = CmsPageForm(instance=page)
        formset = DocumentFormSet(instance=page)

    context = {
        "form": form,
        "formset": formset,
        "page": page,
        "page_title": f"Edit Page: {page.title}",
    }
    # Newsletter management entry (issue #1235): shown only when this page
    # anchors a publication AND the user passes the narrow newsletter
    # check. Generic CMS edit rights (and legacy officer roles) grant
    # nothing here, so directors who can edit the page must not see the link.
    publication = getattr(page, "newsletter_publication", None)
    if publication is not None and can_manage_newsletters(request.user, publication):
        context["newsletter_management_url"] = reverse(
            "newsletters:manage_issue_list", args=[publication.pk]
        )

    return render(request, "cms/edit_page.html", context)


@active_member_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def edit_homepage_content(request, content_id):
    """Edit homepage content with full TinyMCE functionality."""
    # Homepage editing is webmaster-only (no role restrictions)
    if not (
        request.user.is_authenticated
        and has_webmaster_compatibility_access(request.user)
    ):
        return HttpResponseForbidden("Only webmasters can edit homepage content.")

    content = get_object_or_404(HomePageContent, id=content_id)

    if request.method == "POST":
        form = HomePageContentForm(request.POST, instance=content)
        if form.is_valid():
            form.save()
            messages.success(
                request, f'Homepage content "{content.title}" updated successfully!'
            )
            return redirect("home")
    else:
        form = HomePageContentForm(instance=content)

    return render(
        request,
        "cms/edit_homepage.html",
        {
            "form": form,
            "content": content,
            "page_title": f"Edit Homepage: {content.title}",
        },
    )


@active_member_required
@csrf_protect
@require_http_methods(["GET", "POST"])
def create_cms_page(request):
    """Create a new CMS page with full TinyMCE functionality.

    Supports creating subpages (Issue #596): when ?parent=<id> is provided,
    the parent field is pre-set and disabled, is_public is inherited from the
    parent, and role/member permissions are copied from the parent after creation.
    """
    # Get parent page if specified
    parent_id = request.GET.get("parent")
    parent_page = None
    is_subpage = False
    if parent_id:
        parent_page = get_object_or_404(
            Page.objects.prefetch_related("role_permissions", "member_permissions"),
            id=parent_id,
        )
        is_subpage = True

    # Check creation permissions
    if not can_create_in_directory(request.user, parent_page):
        return HttpResponseForbidden(
            "You don't have permission to create pages in this directory."
        )

    if request.method == "POST":
        form = CmsPageForm(request.POST, request.FILES)
        formset = DocumentFormSet(request.POST, request.FILES)

        # When creating a subpage, ensure the parent field cannot be manipulated
        # via POST data. Disable the field so cleaned_data does not override the
        # server-controlled parent set below (security - Issue #596).
        if is_subpage:
            form.fields["parent"].disabled = True
            form.instance.parent = parent_page

        if form.is_valid() and formset.is_valid():
            # Manually trigger model validation (clean()) before save to enforce
            # MAX_CMS_DEPTH limit (Issue #596). Django forms don't automatically
            # call model.clean() unless form.save() calls instance.full_clean().
            page = form.save(commit=False)

            # Re-apply parent for subpages (in case form.save() created a new instance)
            if is_subpage:
                page.parent = parent_page

            try:
                page.full_clean()
                page.save()
            except ValidationError as e:
                # Surface the validation error via the messages framework so it is visible
                messages.error(request, str(e))
                # Don't proceed to save - fall through to re-render the form
            else:
                form.save_m2m()  # Save many-to-many relationships

                # Copy permissions from parent page (Issue #596)
                if is_subpage and parent_page:
                    # Only copy role permissions if child page is private
                    # (PageRolePermission.clean() prevents role perms on public pages)
                    if not page.is_public:
                        for role_perm in parent_page.role_permissions.all():
                            PageRolePermission.objects.get_or_create(
                                page=page, role_name=role_perm.role_name
                            )
                    # Copy member permissions (EDIT access) - applies to both public and private
                    for member_perm in parent_page.member_permissions.all():
                        PageMemberPermission.objects.get_or_create(
                            page=page, member=member_perm.member
                        )

                # Save documents with uploaded_by field
                formset.instance = page
                documents = formset.save(commit=False)
                for document in documents:
                    document.page = page
                    if not document.uploaded_by:
                        document.uploaded_by = request.user
                    document.save()

                # Finalize formset changes (e.g., deletions, post-save hooks)
                formset.save()

                messages.success(request, f'Page "{page.title}" created successfully!')
                return redirect(page.get_absolute_url())
    else:
        initial = {}
        if is_subpage and parent_page:
            initial["parent"] = parent_page.id
            initial["is_public"] = parent_page.is_public
        form = CmsPageForm(initial=initial)

        # Disable the parent field when creating a subpage (Issue #596)
        if is_subpage:
            form.fields["parent"].disabled = True

        formset = DocumentFormSet(queryset=Document.objects.none())

    # Build page title to include parent context for subpages
    if is_subpage and parent_page:
        page_title = f'Create Subpage under "{parent_page.title}"'
    else:
        page_title = "Create New CMS Page"

    return render(
        request,
        "cms/create_page.html",
        {
            "form": form,
            "formset": formset,
            "page_title": page_title,
            "parent_page": parent_page,
            "is_subpage": is_subpage,
        },
    )


# Create your views here.
