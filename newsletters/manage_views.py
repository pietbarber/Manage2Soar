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

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from members.decorators import active_member_required
from newsletters.authorization import (
    can_configure_newsletters,
    can_manage_newsletters,
)

# Same-app reuse: the reader views define the no-store response helper.
from newsletters.forms import NewsletterIssueForm, NewsletterPublicationConfigForm
from newsletters.models import NewsletterIssue, NewsletterPublication
from newsletters.views import _no_store

MANAGE_FORBIDDEN_MESSAGE = (
    "You do not have permission to manage this newsletter. "
    "Newsletter editors are designated per publication; "
    "ask a webmaster if you need access."
)
CONFIGURE_FORBIDDEN_MESSAGE = "Newsletter configuration is webmaster-only."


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
    intro, and flag."""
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
                default_storage.delete(old_logo_name)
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
        form = NewsletterIssueForm(request.POST, request.FILES)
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
        form = NewsletterIssueForm(initial={"year": year, "month": month})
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
