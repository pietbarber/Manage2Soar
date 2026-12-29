"""Management views: editorial workflow and webmaster configuration (issue #1235, PR 3/5).

Authorization uses the narrow newsletter-specific helpers, never general CMS
edit rights: every editorial view requires ``can_manage_newsletters``
(explicit ``PageMemberPermission`` editors on the anchor page, webmasters,
superusers) and every configuration view requires
``can_configure_newsletters`` (webmasters and superusers only — designated
editors may NOT change publication configuration or audience). Directors,
secretaries, and global CMS edit permissions grant nothing here.

Write actions (publish/unpublish/move, PDF replacement) are POST-only, and
every response carries ``Cache-Control: private, no-store`` like the reader
views, so protected management pages are never cached or replayed offline.
"""

import logging

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.storage import storages
from django.db import transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from PIL import Image, UnidentifiedImageError

from members.decorators import active_member_required
from newsletters.authorization import (
    can_configure_newsletters,
    can_manage_newsletters,
)

# Same-app reuse: the reader views define the no-store response helper.
from newsletters.forms import NewsletterIssueForm, NewsletterPublicationConfigForm
from newsletters.models import NewsletterIssue, NewsletterPublication
from newsletters.storage_cleanup import schedule_logo_deletion
from newsletters.storage_errors import STORAGE_ERRORS
from newsletters.views import _no_store
from utils.upload_entropy import newsletter_image_object_name

logger = logging.getLogger(__name__)

MANAGE_FORBIDDEN_MESSAGE = (
    "You do not have permission to manage this newsletter. "
    "Newsletter editors are designated per publication; "
    "ask a webmaster if you need access."
)
CONFIGURE_FORBIDDEN_MESSAGE = "Newsletter configuration is webmaster-only."

# Editorial image upload limits (TinyMCE summaries and intros).
MAX_EDITORIAL_IMAGE_BYTES = 5 * 1024 * 1024
# Format whitelist: extensions derive from the Pillow-decoded format, never
# the user-supplied filename. SVG is deliberately excluded — it is XML that
# can carry scripts, and a sanitizer that allows <img src="….svg"> cannot
# neutralize it.
EDITORIAL_IMAGE_EXTENSIONS = {
    "PNG": "png",
    "JPEG": "jpg",
    "GIF": "gif",
    "WEBP": "webp",
}


def _forbidden(message):
    """403 wrapped with the same no-store hygiene as every other response."""
    return _no_store(HttpResponseForbidden(message))


def _manage_gate(request, publication):
    """Return a 403 response unless the user may manage ``publication``."""
    if not can_manage_newsletters(request.user, publication):
        return _forbidden(MANAGE_FORBIDDEN_MESSAGE)
    return None


def _configure_gate(request):
    """Return a 403 response unless the user is a webmaster/superuser."""
    if not can_configure_newsletters(request.user):
        return _forbidden(CONFIGURE_FORBIDDEN_MESSAGE)
    return None


def _issue_form_response(
    request, form, publication, issue=None, editing=False, force=False
):
    """Render the shared add/edit template with no-store headers."""
    return _no_store(
        render(
            request,
            "newsletters/manage/issue_form.html",
            {
                "form": form,
                "publication": publication,
                "issue": issue,
                "editing": editing,
                "force": force,
            },
        )
    )


def _same_month_issues(publication, year, month):
    """Return the query for a (year, month) group, or None if not matchable.

    Guards the prompt inputs: only well-formed year/month pairs (matching the
    model's validator ranges) are looked up, so crafted query parameters can
    never widen the query.
    """
    if not year or not month:
        return None
    if not (1900 <= year <= 2100) or not (1 <= month <= 12):
        return None
    issues = publication.issues.filter(year=year, month=month)
    return issues if issues.exists() else None


def _int_param(request, name):
    """Parse an optional positive integer query parameter (None when absent/invalid)."""
    try:
        value = int(request.GET.get(name, ""))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


####################################################
# Management hub and configuration (webmaster-only)
####################################################


@active_member_required
@require_GET
def manage_hub(request):
    """Landing page listing the publications the user can manage."""
    publications = [
        publication
        for publication in NewsletterPublication.objects.select_related(
            "page"
        ).order_by("display_name")
        if can_manage_newsletters(request.user, publication)
    ]
    return _no_store(
        render(
            request,
            "newsletters/manage/hub.html",
            {
                "publications": publications,
                "can_configure": can_configure_newsletters(request.user),
            },
        )
    )


@active_member_required
@require_GET
def configure_list(request):
    """Webmaster-only list of all publications with their configuration."""
    denied = _configure_gate(request)
    if denied:
        return denied
    publications = NewsletterPublication.objects.select_related("page").order_by(
        "display_name"
    )
    return _no_store(
        render(
            request,
            "newsletters/manage/configure_list.html",
            {"publications": publications},
        )
    )


@active_member_required
def configure_create(request):
    """Webmaster-only creation of a new publication."""
    denied = _configure_gate(request)
    if denied:
        return denied
    if request.method == "POST":
        # request.FILES carries the optional masthead logo upload (issue #1374).
        form = NewsletterPublicationConfigForm(request.POST, request.FILES)
        if form.is_valid():
            publication = form.save()
            messages.success(
                request, f'Publication "{publication.display_name}" created.'
            )
            return redirect("newsletters:configure_list")
    else:
        form = NewsletterPublicationConfigForm()
    return _no_store(
        render(
            request,
            "newsletters/manage/configure_form.html",
            {"form": form, "publication": None},
        )
    )


@active_member_required
def configure_edit(request, publication_pk):
    """Webmaster-only edit of a publication's anchor page, name, logo,
    intro, and flag.

    A replaced or cleared logo file is deleted only after the save commits
    (``schedule_logo_deletion``), so a rolled-back save never loses the
    file its row still references.
    """
    denied = _configure_gate(request)
    if denied:
        return denied
    publication = get_object_or_404(NewsletterPublication, pk=publication_pk)
    if request.method == "POST":
        # Capture the previous logo path *before* building the form: a
        # ModelForm's validation copies uploaded/cleared values onto the
        # instance, so after is_valid() the old path is no longer readable.
        # Remembering it lets a replaced or cleared logo be removed from
        # public media storage instead of lingering, fetchable by URL.
        old_logo_name = publication.logo.name if publication.logo else ""
        # request.FILES carries the optional masthead logo upload (issue #1374).
        form = NewsletterPublicationConfigForm(
            request.POST, request.FILES, instance=publication
        )
        if form.is_valid():
            form.save()
            new_logo_name = publication.logo.name if publication.logo else ""
            if old_logo_name and new_logo_name != old_logo_name:
                schedule_logo_deletion(old_logo_name)
            messages.success(
                request, f'Publication "{publication.display_name}" updated.'
            )
            return redirect("newsletters:configure_list")
    else:
        form = NewsletterPublicationConfigForm(instance=publication)
    return _no_store(
        render(
            request,
            "newsletters/manage/configure_form.html",
            {"form": form, "publication": publication},
        )
    )


####################################################
# Editorial workflow
####################################################


@active_member_required
@require_GET
def manage_issue_list(request, publication_pk):
    """List a publication's issues (drafts included) with management actions.

    Annotates each issue with ``has_newer``/``has_older``/``solo_edition``
    flags so the template can disable move arrows that have no adjacent
    edition to swap with.
    """
    publication = get_object_or_404(NewsletterPublication, pk=publication_pk)
    denied = _manage_gate(request, publication)
    if denied:
        return denied
    # Model ordering: newest year/month first, then newest edition first.
    issues = list(publication.issues.all())
    # The move arrows swap editions only within one (year, month) group, so
    # an issue with no adjacent edition in its group cannot move; the
    # template disables those arrows instead of rendering a dead button.
    # Computed here in a single pass (months carry only a handful of
    # editions) rather than via a query per row.
    orders_by_group = {}
    for issue in issues:
        orders_by_group.setdefault((issue.year, issue.month), set()).add(
            issue.edition_order
        )
    for issue in issues:
        group = orders_by_group[(issue.year, issue.month)]
        issue.solo_edition = len(group) == 1
        issue.has_newer = issue.edition_order < max(group)
        issue.has_older = issue.edition_order > min(group)
    return _no_store(
        render(
            request,
            "newsletters/manage/issue_list.html",
            {"publication": publication, "issues": issues},
        )
    )


@active_member_required
def issue_add(request, publication_pk):
    """Add a new issue (draft), with the same-month "another edition" prompt.

    When the chosen (year, month) already has editions, the view renders a
    prompt offering edit links for the existing editions and an explicit
    "add another edition" confirmation (``force=1``) instead of silently
    creating a duplicate. ``edition_order`` is assigned under the
    publication-row lock, in the same transaction as the insert.
    """
    publication = get_object_or_404(NewsletterPublication, pk=publication_pk)
    denied = _manage_gate(request, publication)
    if denied:
        return denied

    force = (
        request.POST.get("force") == "1"
        if request.method == "POST"
        else request.GET.get("force") == "1"
    )

    if request.method == "POST":
        # publication_pk scopes the summary editor's image-upload endpoint;
        # the instance has no publication yet on the add path.
        form = NewsletterIssueForm(
            request.POST, request.FILES, publication_pk=publication.pk
        )
        # edition_order is assigned under the publication lock below, not by
        # the editor: remove the field so no submitted value is trusted.
        del form.fields["edition_order"]
        if form.is_valid():
            year = form.cleaned_data["year"]
            month = form.cleaned_data["month"]
            existing = _same_month_issues(publication, year, month)
            if existing is not None and not force:
                return _no_store(
                    render(
                        request,
                        "newsletters/manage/issue_add_prompt.html",
                        {
                            "publication": publication,
                            "year": year,
                            "month": month,
                            "existing": existing,
                        },
                    )
                )
            with transaction.atomic():
                instance = form.save(commit=False)
                instance.publication = publication
                instance.created_by = request.user
                instance.updated_by = request.user
                # The lock taken by next_edition_order() is only held until
                # this transaction commits, so the insert must happen here.
                instance.edition_order = NewsletterIssue.next_edition_order(
                    publication, year, month
                )
                # Explicit model validation on the final row (form
                # validation ran before edition_order was assigned).
                instance.full_clean()
                instance.save()
            messages.success(request, f"Issue {instance} added as a draft.")
            return redirect(
                "newsletters:manage_issue_list", publication_pk=publication.pk
            )
    else:
        year = _int_param(request, "year")
        month = _int_param(request, "month")
        existing = _same_month_issues(publication, year, month)
        if existing is not None and not force:
            return _no_store(
                render(
                    request,
                    "newsletters/manage/issue_add_prompt.html",
                    {
                        "publication": publication,
                        "year": year,
                        "month": month,
                        "existing": existing,
                    },
                )
            )
        form = NewsletterIssueForm(
            initial={"year": year, "month": month}, publication_pk=publication.pk
        )
        del form.fields["edition_order"]

    return _issue_form_response(request, form, publication, force=force)


@active_member_required
def issue_edit(request, issue_pk):
    """Edit an issue's metadata and optionally replace its PDF.

    Replacement goes through ``NewsletterIssue.apply_edits``: an atomic swap
    whose replaced object is retired (kept for the recovery window) only when
    it is app-managed and unreferenced — legacy objects are never touched.
    """
    issue = get_object_or_404(
        NewsletterIssue.objects.select_related("publication"), pk=issue_pk
    )
    publication = issue.publication
    denied = _manage_gate(request, publication)
    if denied:
        return denied
    if request.method == "POST":
        form = NewsletterIssueForm(request.POST, request.FILES, instance=issue)
        if form.is_valid():
            issue.apply_edits(form.cleaned_data, request.user)
            messages.success(request, f"Issue {issue} updated.")
            return redirect(
                "newsletters:manage_issue_list", publication_pk=publication.pk
            )
    else:
        form = NewsletterIssueForm(instance=issue)
    return _issue_form_response(request, form, publication, issue=issue, editing=True)


def _get_manageable_issue(request, issue_pk):
    """Fetch an issue for a managed action, or ``(None, response)`` when forbidden.

    The publication is reachable as ``issue.publication`` (loaded by
    ``select_related``), so it is not returned separately; callers should
    branch on ``issue is None`` to let type checkers narrow both values.
    """
    issue = get_object_or_404(
        NewsletterIssue.objects.select_related("publication"), pk=issue_pk
    )
    denied = _manage_gate(request, issue.publication)
    if denied:
        return None, denied
    return issue, None


@active_member_required
@require_POST
def issue_publish(request, issue_pk):
    """Publish a draft (POST-only action)."""
    issue, denied = _get_manageable_issue(request, issue_pk)
    if issue is None:
        return denied
    try:
        issue.publish(request.user)
        messages.success(request, f"Issue {issue} published.")
    except ValidationError as exc:
        if hasattr(exc, "message_dict"):
            detail = "; ".join(
                f"{field}: {', '.join(errs)}"
                for field, errs in exc.message_dict.items()
            )
        else:
            detail = "; ".join(exc.messages)
        messages.error(request, f"Could not publish: {detail}")
    return redirect(
        "newsletters:manage_issue_list", publication_pk=issue.publication.pk
    )


@active_member_required
@require_POST
def issue_unpublish(request, issue_pk):
    """Revert a published issue to draft (POST-only action)."""
    issue, denied = _get_manageable_issue(request, issue_pk)
    if issue is None:
        return denied
    issue.unpublish()
    messages.success(request, f"Issue {issue} reverted to draft.")
    return redirect(
        "newsletters:manage_issue_list", publication_pk=issue.publication.pk
    )


@active_member_required
@require_POST
def issue_move(request, issue_pk):
    """Swap an edition's position within its month (POST-only action).

    ``direction`` is "newer" or "older"; reordering is serialized by the
    publication-row lock in ``NewsletterIssue.move``.
    """
    issue, denied = _get_manageable_issue(request, issue_pk)
    if issue is None:
        return denied
    direction = request.POST.get("direction")
    if direction not in ("newer", "older"):
        messages.error(request, "Invalid reorder direction.")
    else:
        if issue.move(newer=direction == "newer", user=request.user):
            messages.success(request, f"Issue {issue} moved {direction}.")
        else:
            messages.info(request, f"Issue {issue} is already at the {direction} edge.")
    return redirect(
        "newsletters:manage_issue_list", publication_pk=issue.publication.pk
    )


####################################################
# Editorial image uploads (TinyMCE)
####################################################


@active_member_required
@require_POST
def upload_editorial_image(request, publication_pk):
    """Store a TinyMCE image upload for one publication (issue #1374 review).

    Replaces the generic ``members:tinymce_image_upload`` endpoint for
    newsletter editors: that endpoint is CSRF-exempt and writes unvalidated
    bytes to public media storage. Here the upload is gated by
    ``can_manage_newsletters`` (covering both designated publication editors
    and webmasters), CSRF-protected like every other non-exempt POST,
    validated with Pillow (PNG/JPEG/GIF/WEBP whitelist, a size cap, and
    Pillow's decompression-bomb pixel-count guard),
    and written to the private ``newsletters`` storage alias. Reader
    delivery goes through ``newsletters:publication_media``, which
    re-checks page access on every request.

    Note the publication-keyed prefix: images uploaded while an issue is
    still a draft are visible to anyone with page access once uploaded —
    draft-status gating applies to issues, not to their stored images
    (documented policy, approved by the project owner during the PR
    #1376 review; see docs/newsletter-editor-guide.md and the pinned
    policy test ``test_draft_issue_images_follow_page_access``).

    Replies with ``{"location": <gated delivery URL>}``, the JSON shape
    TinyMCE's upload handler expects (static/js/newsletters-tinymce-upload.js).
    Storage-backend failures — filesystem ``OSError`` as well as Google
    Cloud Storage API errors (``GoogleAPICallError`` subclasses like
    Forbidden or ServiceUnavailable) — are logged and reported as a JSON
    500 error message rather than an HTML error page TinyMCE cannot parse.
    """
    publication = get_object_or_404(NewsletterPublication, pk=publication_pk)
    denied = _manage_gate(request, publication)
    if denied:
        return denied

    upload = request.FILES.get("file")
    if upload is None:
        return _no_store(JsonResponse({"error": "No file was uploaded."}, status=400))
    if upload.size > MAX_EDITORIAL_IMAGE_BYTES:
        return _no_store(
            JsonResponse({"error": "Image is too large (5 MB maximum)."}, status=400)
        )

    # Structural validation before storing: the extension is derived from
    # the decoded format, never the user-supplied filename, so a text file
    # renamed to .png (or an SVG, which Pillow cannot identify as an image
    # format) is rejected outright.
    try:
        with Image.open(upload) as image:
            image.verify()
            image_format = (image.format or "").upper()
    except Image.DecompressionBombError:
        # Pillow refuses images above twice its MAX_IMAGE_PIXELS budget.
        # The error derives straight from Exception, so it needs its own
        # arm here or it escapes as a 500.
        return _no_store(
            JsonResponse({"error": "Image dimensions are too large."}, status=400)
        )
    except (UnidentifiedImageError, OSError, ValueError):
        image_format = ""
    extension = EDITORIAL_IMAGE_EXTENSIONS.get(image_format)
    if extension is None:
        return _no_store(
            JsonResponse(
                {"error": "Only PNG, JPEG, GIF, and WEBP images are accepted."},
                status=400,
            )
        )

    # verify() leaves the file positioned arbitrarily; storage reads from
    # the current position, so rewind before saving the original bytes.
    upload.seek(0)
    object_name = newsletter_image_object_name(publication.pk, upload.name, extension)
    try:
        storages["newsletters"].save(object_name, upload)
    except STORAGE_ERRORS:
        logger.warning(
            "Editorial image upload failed to save %s", object_name, exc_info=True
        )
        return _no_store(
            JsonResponse({"error": "Upload failed; please try again."}, status=500)
        )
    return _no_store(
        JsonResponse(
            {
                "location": reverse(
                    "newsletters:publication_media",
                    args=[publication.pk, object_name.rsplit("/", 1)[-1]],
                )
            }
        )
    )
