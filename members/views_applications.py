"""Views for the membership application form, its review and the waiting list.

``membership_application`` is the applicant's form. A valid submission is saved
as ``pending``, and ``notify_membership_managers_of_new_application`` from
``members.signals`` is called in the same transaction.
``membership_application_status`` shows an applicant the state of an
application and handles its withdrawal, calling
``notify_membership_managers_of_withdrawal`` once it is saved.

``membership_application_detail`` is the review page. It dispatches on the
posted ``review_action`` while holding a row lock on the application; approval
itself is ``MembershipApplication.approve_application`` in
``members.models_applications``. The account-setup e-mail is queued with
``transaction.on_commit``, and only when ``_member_link_was_new`` shows that
this request made the link, so that a repeated or concurrent approval does not
send it again. The other review actions send no e-mail from this module.

``membership_waitlist`` reorders the waiting list by rewriting
``waitlist_position`` values.
"""

import logging
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.mail import send_mail
from django.db import models, transaction
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from members.authorization import (
    has_membership_application_modify_access,
    has_membership_application_view_access,
)
from siteconfig.models import SiteConfiguration
from utils.email import enforce_noreply_from_email

from .account_emails import send_account_setup_email
from .decorators import non_kiosk_member_required
from .forms_applications import (
    MembershipApplicationForm,
    MembershipApplicationReviewForm,
)
from .models_applications import (
    MembershipApplication,
    SSAMemberConflict,
    find_member_by_ssa_number,
)
from .utils.permissions import can_view_contact_field

logger = logging.getLogger(__name__)
APPLICATION_WITHDRAWAL_SALT = "members.application-withdrawal"
APPLICATION_WITHDRAWAL_MAX_AGE = 30 * 24 * 60 * 60
WITHDRAWABLE_APPLICATION_STATUSES = (
    "pending",
    "under_review",
    "additional_info_needed",
)


def _application_withdrawal_token(application):
    return signing.dumps(
        {"application_id": str(application.application_id)},
        salt=APPLICATION_WITHDRAWAL_SALT,
    )


def _valid_application_withdrawal_token(application, token):
    if not token:
        return False
    try:
        payload = signing.loads(
            token,
            salt=APPLICATION_WITHDRAWAL_SALT,
            max_age=APPLICATION_WITHDRAWAL_MAX_AGE,
        )
    except signing.BadSignature:
        return False
    return payload.get("application_id") == str(application.application_id)


def _send_account_setup_email_safely(member, application_id):
    try:
        send_account_setup_email(member)
    except Exception:
        logger.exception(
            "Failed to send account setup email for application %s and member %s",
            application_id,
            member.pk,
        )


def _can_view_membership_applications(user):
    """Return True when the user may view membership applications/waitlist."""
    return has_membership_application_view_access(user)


def _can_modify_membership_applications(user):
    """Return True when the user may modify membership applications/waitlist."""
    return has_membership_application_modify_access(user)


@ensure_csrf_cookie
@require_http_methods(["GET", "POST"])
def membership_application(request):
    """
    Public membership application form for non-logged-in users.

    Per Issue #245 requirements:
    - Must be available to users who are NOT logged in
    - Must NOT work if user IS logged in
    """

    # Check if user is logged in - reject if they are
    if request.user.is_authenticated:
        messages.error(
            request,
            "You are already logged in. If you need to update your membership information, "
            "please use your member profile or contact our membership managers.",
        )
        return redirect("home")

    # Get site configuration
    config = SiteConfiguration.objects.first()
    if not config or not config.membership_application_enabled:
        messages.error(
            request,
            "Membership applications are currently not available. "
            "Please contact us directly for membership information.",
        )
        return redirect("home")

    if request.method == "POST":
        form = MembershipApplicationForm(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    # Create the application
                    application = form.save(commit=False)
                    application.status = "pending"
                    application.save()

                    logger.info(
                        f"New membership application submitted: {application.email} "
                        f"({application.first_name} {application.last_name}) - ID: {application.application_id}"
                    )

                    # Trigger notification to membership managers
                    # Import here to avoid circular imports
                    from .signals import notify_membership_managers_of_new_application

                    notify_membership_managers_of_new_application(application)

                    messages.success(
                        request,
                        f"Thank you, {application.first_name}! Your membership application has been submitted successfully. "
                        f"Our membership managers will review your application and contact you within 1-2 business days. "
                        f"Your application ID is: {application.application_id}",
                    )

                    # Redirect to confirmation page with application ID
                    status_url = reverse(
                        "members:membership_application_status",
                        kwargs={"application_id": application.application_id},
                    )
                    token = _application_withdrawal_token(application)
                    return HttpResponseRedirect(
                        f"{status_url}?{urlencode({'withdrawal_token': token})}"
                    )

            except Exception as e:
                logger.error(f"Failed to save membership application: {e}")
                messages.error(
                    request,
                    "There was an error processing your application. Please try again or contact us directly.",
                )
        else:
            messages.error(
                request,
                "Please correct the errors below and submit your application again.",
            )
    else:
        # Check for OAuth2 prefill data (Issue #164)
        initial_data = {}
        oauth2_prefill = request.session.get("oauth2_prefill")
        if oauth2_prefill:
            initial_data = {
                "email": oauth2_prefill.get("email", ""),
                "first_name": oauth2_prefill.get("first_name", ""),
                "last_name": oauth2_prefill.get("last_name", ""),
            }

        form = MembershipApplicationForm(initial=initial_data)

    # Check if user came from OAuth2 redirect and clear session data
    from_oauth2 = False
    if "oauth2_prefill" in request.session:
        from_oauth2 = request.session["oauth2_prefill"].get("from_oauth2", False)
        # Clear the session data after use
        del request.session["oauth2_prefill"]

    return render(
        request,
        "members/membership_application.html",
        {
            "form": form,
            "config": config,
            "from_oauth2": from_oauth2,
            "page_title": (
                f"Membership Application - {config.club_name}"
                if config
                else "Membership Application"
            ),
        },
    )


@non_kiosk_member_required
def membership_applications_list(request):
    """
    List of membership applications for authorized club roles.
    Directors have read-only visibility.
    """

    # Check if user has permission to view memberships
    if not _can_view_membership_applications(request.user):
        raise PermissionDenied(
            "You do not have permission to view membership applications."
        )

    # Get filter parameters
    # Default to 'active' instead of 'all'
    status_filter = request.GET.get("status", "active")
    search_query = request.GET.get("q", "").strip()

    # Build queryset
    from django.db import models

    applications = MembershipApplication.objects.select_related(
        "reviewed_by", "member_account"
    )

    if status_filter == "active":
        # Show only applications that need attention (exclude approved/rejected/withdrawn)
        applications = applications.exclude(
            status__in=["approved", "rejected", "withdrawn"]
        )
    elif status_filter != "all":
        applications = applications.filter(status=status_filter)

    if search_query:
        applications = applications.filter(
            models.Q(first_name__icontains=search_query)
            | models.Q(last_name__icontains=search_query)
            | models.Q(email__icontains=search_query)
        )

    # Order applications - pending first, then by submission date
    applications = applications.order_by(
        models.Case(
            models.When(status="pending", then=0),
            models.When(status="under_review", then=1),
            models.When(status="additional_info_needed", then=2),
            models.When(status="waitlisted", then=3),
            default=4,
        ),
        "waitlist_position",  # For waitlisted applications
        "-submitted_at",
    )

    # Get counts for status badges
    status_counts = MembershipApplication.objects.values("status").annotate(
        count=models.Count("id")
    )
    status_counts_dict = {item["status"]: item["count"] for item in status_counts}

    return render(
        request,
        "members/membership_applications_list.html",
        {
            "applications": applications,
            "status_filter": status_filter,
            "search_query": search_query,
            "status_counts": status_counts_dict,
            "status_choices": MembershipApplication.STATUS_CHOICES,
            "can_modify": _can_modify_membership_applications(request.user),
        },
    )


@non_kiosk_member_required
def membership_application_detail(request, application_id):
    """
    Detailed view of a membership application.
    Directors have read-only visibility.
    """

    # Check read permissions
    if not _can_view_membership_applications(request.user):
        raise PermissionDenied(
            "You do not have permission to view membership applications."
        )

    can_modify = _can_modify_membership_applications(request.user)

    # Get the application
    application = get_object_or_404(
        MembershipApplication, application_id=application_id
    )

    # On an error re-render, the hidden snapshot must stay in sync with the
    # value the bound SSA input was rendered with, not jump to the refreshed
    # stored value (#1061 review). None means "this is not a re-render of a
    # bound POST" and the template falls back to the stored value.
    ssa_member_number_snapshot = None
    # Same render-time snapshot for the FAA certificate number (#1227).
    pilot_certificate_number_snapshot = None

    if request.method == "POST":
        if not can_modify:
            raise PermissionDenied(
                "Directors have read-only access to membership applications."
            )

        review_form = MembershipApplicationReviewForm(
            request.POST, instance=application
        )

        # Handle review action
        review_action = request.POST.get("review_action")

        if review_action and review_form.is_valid():
            try:
                with transaction.atomic():
                    application = review_form.save(commit=False)
                    # review_form.save(commit=False) applies the hidden status
                    # field posted by the client, so a stale review page could
                    # otherwise spoof the reviewed-status checks below. Consult
                    # the persisted row instead (also covers a second reviewer
                    # approving/rejecting while this page was open). Lock it:
                    # the lock is held until the transaction ends, so the
                    # status read, the corrections/notes saves and the approval
                    # actions all run serialized against concurrent reviews of
                    # this application (#1061 review).
                    locked_application = (
                        MembershipApplication.objects.select_for_update()
                        .filter(pk=application.pk)
                        .first()
                    )
                    if locked_application is None:
                        raise ValueError("Membership application no longer exists.")
                    persisted_status = locked_application.status

                    # The review form's SSA field is optional, so a stale page
                    # posted WITHOUT the key would blank the stored number via
                    # construct_instance — bypassing the conflict check and
                    # creating a duplicate member. Keep the stored value when
                    # the POST omitted the field; an explicitly posted (even if
                    # empty) value is still a valid correction (#1061 review).
                    if "ssa_member_number" not in request.POST:
                        application.ssa_member_number = (
                            locked_application.ssa_member_number
                        )
                    # Same protection for the FAA certificate number (#1227):
                    # an older cached review form posted WITHOUT the new key
                    # must never erase a stored value.
                    if "pilot_certificate_number" not in request.POST:
                        application.pilot_certificate_number = (
                            locked_application.pilot_certificate_number
                        )

                    # Approving from a stale page must not persist a
                    # superseded identifier: if another reviewer saved a
                    # correction after this page loaded, the posted value
                    # differs from the locked stored value, and approving
                    # would write the stale number over the correction via
                    # _record_approval() (#1061 review). Covers both the SSA
                    # member number and the FAA certificate number (#1227).
                    # The correction actions are exempt — saving a correction
                    # is exactly how the value is supposed to change.
                    if review_action in (
                        "approve",
                        "approve_existing_member",
                    ) and (
                        (application.ssa_member_number or "").strip()
                        != (locked_application.ssa_member_number or "").strip()
                        or (application.pilot_certificate_number or "").strip()
                        != (locked_application.pilot_certificate_number or "").strip()
                    ):
                        raise ValueError(
                            "An identifier on this review page does not match "
                            "the saved value — either it was corrected while "
                            "you were reviewing, or you just edited it on this "
                            "page without saving. Nothing was changed; to "
                            "apply a correction, use Save Corrections first, "
                            "then reload the page and approve."
                        )

                    # save_corrections/save_notes are the intended way to
                    # correct the SSA number, so the mismatch guard above
                    # exempts them — but a stale page posts the value it
                    # rendered with and would silently revert a correction
                    # saved after this page loaded. The template posts a
                    # snapshot of the stored value as of render time: if
                    # the stored value has moved on since the page rendered
                    # and the posted value differs from the stored one too,
                    # the page is stale — keep the stored value instead of
                    # overwriting it with the stale one (#1061 review).
                    if review_action in ("save_corrections", "save_notes"):
                        stored_ssa = (
                            locked_application.ssa_member_number or ""
                        ).strip()
                        posted_ssa = (application.ssa_member_number or "").strip()
                        rendered_ssa = (
                            request.POST.get("ssa_member_number_snapshot") or ""
                        ).strip()
                        if (
                            "ssa_member_number" in request.POST
                            and posted_ssa != stored_ssa
                            and rendered_ssa != stored_ssa
                        ):
                            application.ssa_member_number = (
                                locked_application.ssa_member_number
                            )
                            messages.warning(
                                request,
                                "The SSA member number was corrected while "
                                "this review page was open, so the change you "
                                "made to it was not saved — the current value "
                                "was kept. Reload the page to review the "
                                "current number.",
                            )
                        # Identical staleness protection for the FAA
                        # certificate number (#1227).
                        stored_faa = (
                            locked_application.pilot_certificate_number or ""
                        ).strip()
                        posted_faa = (
                            application.pilot_certificate_number or ""
                        ).strip()
                        rendered_faa = (
                            request.POST.get("pilot_certificate_number_snapshot") or ""
                        ).strip()
                        if (
                            "pilot_certificate_number" in request.POST
                            and posted_faa != stored_faa
                            and rendered_faa != stored_faa
                        ):
                            application.pilot_certificate_number = (
                                locked_application.pilot_certificate_number
                            )
                            messages.warning(
                                request,
                                "The FAA pilot certificate number was "
                                "corrected while this review page was open, so "
                                "the change you made to it was not saved — the "
                                "current value was kept. Reload the page to "
                                "review the current number.",
                            )

                    if review_action == "approve":
                        # Approve the application and create member account
                        member = application.approve_application(
                            reviewed_by=request.user
                        )
                        # Gate the setup email (and the message) on whether
                        # THIS call performed the link. Under the model's row
                        # lock, a stale or concurrent submission finds the row
                        # already approved and linked, and would otherwise
                        # re-send the account-setup email (#1061 review).
                        link_was_new = getattr(
                            application, "_member_link_was_new", False
                        )
                        if link_was_new:
                            transaction.on_commit(
                                lambda: _send_account_setup_email_safely(
                                    member, application.application_id
                                )
                            )

                        if not link_was_new:
                            messages.success(
                                request,
                                f"Application was already approved for {application.full_name}. "
                                f"Member status remains '{member.membership_status}'.",
                            )
                        else:
                            messages.success(
                                request,
                                f"Application approved! Member account created for {application.full_name}. "
                                f"They have been assigned the status '{member.membership_status}'. "
                                "An account setup email will be attempted after this change is saved.",
                            )

                        logger.info(
                            f"Application {application.application_id} approved by {request.user}"
                        )

                    elif review_action == "approve_existing_member":
                        # Reuse the existing member record that already holds
                        # this SSA number (#1061). Requires explicit review of
                        # the member comparison and the confirmation checkbox.
                        confirmed = bool(
                            review_form.cleaned_data.get("confirm_same_person")
                        )
                        if not confirmed:
                            messages.error(
                                request,
                                "To approve as an existing member, first review the "
                                "member comparison above and check the confirmation "
                                "box. Nothing has been changed.",
                            )
                        elif persisted_status == "rejected":
                            # A stale page must not overturn a rejection: the
                            # reuse action only applies while the application
                            # is still awaiting review.
                            messages.error(
                                request,
                                "This application has already been rejected, so "
                                "it cannot be approved. Nothing has been changed.",
                            )
                        else:
                            # The confirmation must be tied to the exact member
                            # record shown in the comparison panel (#1061
                            # review): recompute the match from the persisted
                            # SSA number and require the displayed member ID
                            # to be present and still be the match before any
                            # member is changed. A MISSING ID is rejected too,
                            # not fallen through to reuse: the
                            # approve_existing_member button only renders while
                            # the panel shows a conflict, so a POST without the
                            # hidden ID means the page was stale or tampered
                            # with (#1061 review). Two paths change no member
                            # and are allowed through: an already closed
                            # application (the model returns the linked member
                            # or refuses under its row lock), and a number no
                            # member holds any more (approval falls through to
                            # creating a new account; the model re-checks under
                            # its lock and raises SSAMemberConflict if a match
                            # appears in the meantime).
                            confirmed_member_id = (
                                request.POST.get("confirmed_member_id") or ""
                            ).strip()
                            conflicting_member = find_member_by_ssa_number(
                                application.ssa_member_number
                            )
                            if (
                                conflicting_member is not None
                                and persisted_status
                                not in ("approved", "rejected", "withdrawn")
                                and (
                                    not confirmed_member_id
                                    or str(conflicting_member.pk) != confirmed_member_id
                                )
                            ):
                                messages.error(
                                    request,
                                    "The member record you confirmed is no "
                                    "longer the match for this application's "
                                    "SSA member number — it was corrected or "
                                    "the match changed (or the confirmation "
                                    "came from a stale page). Nothing has "
                                    "been changed; review the updated "
                                    "comparison and confirm again.",
                                )
                            else:
                                member = application.approve_application(
                                    reviewed_by=request.user,
                                    confirm_existing_member=(
                                        conflicting_member is not None
                                    ),
                                    confirmed_member_id=confirmed_member_id or None,
                                )
                                # Gate the email on whether THIS call actually
                                # performed the link (the model sets the flag
                                # under the row lock), so two concurrent
                                # reviews of the same pending application do
                                # not both schedule a second setup email.
                                # Also suppress it when the application's
                                # email is held by another account: the
                                # reused member keeps its existing address
                                # (the model flags _member_email_conflict),
                                # so the setup link would go to the wrong
                                # person (#1061 review).
                                link_was_new = getattr(
                                    application, "_member_link_was_new", True
                                )
                                email_conflict = bool(
                                    getattr(
                                        application, "_member_email_conflict", False
                                    )
                                )
                                # The model also refuses to move a protected
                                # identity's email (staff/club-role accounts)
                                # without superuser review; the setup link must
                                # not go to that account's unchanged address
                                # either (#1061 review).
                                email_protected_hold = bool(
                                    getattr(
                                        application,
                                        "_member_email_protected_hold",
                                        False,
                                    )
                                )
                                if (
                                    link_was_new
                                    and not email_conflict
                                    and not email_protected_hold
                                ):
                                    transaction.on_commit(
                                        lambda: _send_account_setup_email_safely(
                                            member, application.application_id
                                        )
                                    )

                                if not link_was_new:
                                    messages.success(
                                        request,
                                        f"Application was already approved to "
                                        f"existing member {member} "
                                        f"(#{member.pk}).",
                                    )
                                elif conflicting_member is None:
                                    messages.success(
                                        request,
                                        f"No member record with that SSA number "
                                        f"was found, so a new member account was "
                                        f"created for "
                                        f"{application.full_name}. They have "
                                        f"been assigned the status "
                                        f"'{member.membership_status}'. An "
                                        f"account setup email will be attempted "
                                        f"after this change is saved.",
                                    )
                                else:
                                    messages.success(
                                        request,
                                        f"Application approved as existing "
                                        f"member {member} (#{member.pk}, "
                                        f"'{member.membership_status}'). Their "
                                        f"member number and history are "
                                        f"preserved."
                                        + (
                                            " An account setup email will be "
                                            "attempted after this change is "
                                            "saved."
                                            if not email_conflict
                                            and not email_protected_hold
                                            else " No account setup email was "
                                            "scheduled — the reused member's "
                                            "email was left unchanged (see the "
                                            "note below)."
                                        ),
                                    )

                                if email_protected_hold:
                                    # The reused account is a protected
                                    # identity (staff or club-role holder)
                                    # and the application's email differs
                                    # from the one it already has; the model
                                    # refused to re-point it, so surface that
                                    # rather than silently keeping the old
                                    # address (#1061 review).
                                    messages.warning(
                                        request,
                                        f"Note: {member} is a protected "
                                        f"account (staff or club officer) and "
                                        f"the application lists a different "
                                        f"email address, so the email was not "
                                        f"changed and no account setup email "
                                        f"was scheduled. A superuser needs to "
                                        f"review the contact change.",
                                    )

                                if email_conflict:
                                    # The application's email is still owned by
                                    # another account, so the reused member
                                    # keeps its existing address (#1061
                                    # review) and the setup email was
                                    # suppressed: surface both instead of
                                    # letting the applicant never hear back.
                                    messages.warning(
                                        request,
                                        f"Note: the application's email address "
                                        f"is already used by another member "
                                        f"account, so {member}'s email was left "
                                        f"unchanged and no account setup email "
                                        f"was scheduled. Resolve the email "
                                        f"manually if the applicant's address "
                                        f"should replace it.",
                                    )

                                logger.info(
                                    "Application %s approved as existing "
                                    "member %s by %s",
                                    application.application_id,
                                    member.pk,
                                    request.user,
                                )

                    elif review_action == "save_corrections":
                        # Persist reviewer corrections (e.g. a wrong SSA number)
                        # without touching the application status. The form is
                        # hidden for closed applications; guard against direct
                        # POSTs and stale pages too, using the persisted status
                        # (the posted hidden field is not trustworthy). A
                        # withdrawn application is as closed as an
                        # approved/rejected one: it can never be approved
                        # again, so corrections must not mutate it (#1061
                        # review).
                        if persisted_status in (
                            "approved",
                            "rejected",
                            "withdrawn",
                        ):
                            messages.error(
                                request,
                                "Corrections cannot be saved: this application "
                                "has already been reviewed.",
                            )
                        else:
                            application.save(
                                update_fields=[
                                    "admin_notes",
                                    "ssa_member_number",
                                    "pilot_certificate_number",
                                ]
                            )
                            messages.success(
                                request,
                                "Corrections saved. The SSA-number conflict check "
                                "has been rerun with the updated values.",
                            )
                            remaining_conflict = find_member_by_ssa_number(
                                application.ssa_member_number
                            )
                            if remaining_conflict:
                                messages.info(
                                    request,
                                    f"Note: the SSA number still belongs to an "
                                    f"existing member — {remaining_conflict} "
                                    f"(#{remaining_conflict.pk}, "
                                    f"{remaining_conflict.membership_status}).",
                                )
                            logger.info(
                                f"Application {application.application_id} "
                                f"corrections saved by {request.user}"
                            )

                    elif review_action == "waitlist":
                        # Same stale-page guard as save_corrections/save_notes:
                        # a closed application (approved/rejected/withdrawn)
                        # must not be flipped to waitlisted (#1061 review).
                        if persisted_status in ("approved", "rejected", "withdrawn"):
                            messages.error(
                                request,
                                "Cannot add to waiting list: this application "
                                "has already been reviewed.",
                            )
                        else:
                            application.add_to_waitlist(reviewed_by=request.user)
                            messages.success(
                                request,
                                f"Application added to waiting list at position {application.waitlist_position}.",
                            )

                            # TODO: Send waitlist email to applicant
                            logger.info(
                                f"Application {application.application_id} waitlisted by {request.user}"
                            )

                    elif review_action == "reject":
                        # Same stale-page guard as save_corrections/save_notes:
                        # a closed application must not be re-decided (#1061
                        # review).
                        if persisted_status in ("approved", "rejected", "withdrawn"):
                            messages.error(
                                request,
                                "Cannot reject: this application has already "
                                "been reviewed.",
                            )
                        else:
                            application.reject_application(reviewed_by=request.user)
                            messages.success(request, "Application has been rejected.")

                            # TODO: Send rejection email to applicant
                            logger.info(
                                f"Application {application.application_id} rejected by {request.user}"
                            )

                    elif review_action == "need_info":
                        # Same stale-page guard as save_corrections/save_notes:
                        # a closed application must not be reopened for more
                        # information (#1061 review).
                        if persisted_status in ("approved", "rejected", "withdrawn"):
                            messages.error(
                                request,
                                "Cannot request additional information: this "
                                "application has already been reviewed.",
                            )
                        else:
                            application.status = "additional_info_needed"
                            application.reviewed_by = request.user
                            application.reviewed_at = timezone.now()
                            application.admin_notes = review_form.cleaned_data.get(
                                "admin_notes", ""
                            )
                            application.save(
                                update_fields=[
                                    "status",
                                    "reviewed_by",
                                    "reviewed_at",
                                    "admin_notes",
                                ]
                            )

                            messages.success(
                                request,
                                f"Application marked as needing additional information. "
                                f"Next steps: 1) Add notes below about what information is needed, "
                                f"2) Contact {application.first_name} {application.last_name} at "
                                f"{application.email} or {application.phone} to request the missing information.",
                            )

                            # TODO: Send request for more info email to applicant
                            logger.info(
                                f"Application {application.application_id} needs more info - marked by {request.user}"
                            )

                    elif review_action == "save_notes":
                        # Same guard as save_corrections: a stale page must not
                        # write notes or an SSA correction onto a closed
                        # application (approved, rejected or withdrawn) — the
                        # posted hidden status field is not trustworthy.
                        if persisted_status in (
                            "approved",
                            "rejected",
                            "withdrawn",
                        ):
                            messages.error(
                                request,
                                "Notes cannot be saved: this application "
                                "has already been reviewed.",
                            )
                        else:
                            # Just save the notes and any corrected identifier
                            # without changing status (form.save(commit=False)
                            # already updated application.admin_notes,
                            # application.ssa_member_number and
                            # application.pilot_certificate_number from the
                            # submitted form values).
                            application.save(
                                update_fields=[
                                    "admin_notes",
                                    "ssa_member_number",
                                    "pilot_certificate_number",
                                ]
                            )
                            messages.success(request, "Notes saved successfully.")
                            logger.info(
                                f"Application {application.application_id} notes updated by {request.user}"
                            )

                    # Redirect back to application review page
                    return redirect(
                        "members:membership_application_detail",
                        application_id=application.application_id,
                    )

            except SSAMemberConflict as conflict:
                # Actionable message instead of a raw database uniqueness
                # error: name the existing record and point at the resolution
                # options on this page (#1061).
                logger.warning(
                    "SSA-number conflict approving application %s: %s",
                    application.application_id,
                    conflict,
                )
                messages.error(
                    request,
                    f"Cannot approve: the SSA member number already belongs to "
                    f"an existing member — {conflict.member} "
                    f"(#{conflict.member.pk}, {conflict.member.membership_status}). "
                    f"Review the member comparison below to approve as that "
                    f"member, or correct the SSA number if this is a different "
                    f"person.",
                )
            except Exception as e:
                logger.error(f"Error processing application review: {e}")
                messages.error(
                    request,
                    f"There was an error processing your review: {str(e)}. "
                    f"Please check that all required information is complete and try again.",
                )
        else:
            # Provide specific error details when form validation fails
            action_name = dict(MembershipApplicationReviewForm.REVIEW_ACTIONS).get(
                review_action, "Unknown action"
            )
            error_messages = []

            if review_form.errors:
                for field, errors in review_form.errors.items():
                    for error in errors:
                        if field == "__all__":
                            error_messages.append(f"Form error: {error}")
                        else:
                            field_name = (
                                review_form.fields[field].label
                                or field.replace("_", " ").title()
                            )
                            error_messages.append(f"{field_name}: {error}")

            if error_messages:
                messages.error(
                    request,
                    f"Cannot {action_name.lower()}: {'; '.join(error_messages)}",
                )
            elif not review_action:
                messages.error(
                    request,
                    "Please select an action (Approve, Waitlist, etc.) and try again.",
                )
            else:
                messages.error(
                    request,
                    f"Cannot {action_name.lower()}: Please check all required fields and try again.",
                )
    else:
        review_form = MembershipApplicationReviewForm(instance=application)

    if request.method == "POST":
        # A POST that fails validation or an errored action re-renders this
        # page, but review_form.save(commit=False) already copied the posted
        # (and unsaved) edits onto the in-memory instance. Reload the row so
        # the conflict lookup, the hidden snapshot fields and any template
        # logic use the persisted application, not the failed submission's
        # values (#1061 review). Success paths redirect before this point, so
        # this only ever runs for re-renders. The bound review_form still
        # shows the reviewer's typed edits.

        # Capture the snapshot the page was rendered with BEFORE refreshing
        # the row: the bound input still holds the submitted SSA value, so
        # the re-render must pair it with the same snapshot. Rendering the
        # refreshed stored value instead would pair the reviewer's input
        # with a snapshot of a value it never showed, and a later Save
        # Notes from the re-rendered page would slip past the stale-write
        # guard and silently revert the correction (#1061 review).
        if review_form.is_bound:
            ssa_member_number_snapshot = review_form.data.get(
                "ssa_member_number_snapshot"
            )
            pilot_certificate_number_snapshot = review_form.data.get(
                "pilot_certificate_number_snapshot"
            )
        application.refresh_from_db()

        # The approval-error paths recompute the hidden confirmed-member ID
        # from the freshly reloaded application, but a re-rendered form would
        # otherwise still show the confirmation checkbox CHECKED — the
        # reviewer could press the approve button again against a stale
        # comparison without re-reading it. Clear the confirmation on every
        # re-render so approval always requires a fresh, explicit check
        # (#1061 review). QueryDict.copy() is mutable, and ``data`` is a plain
        # attribute on a bound form, so this does not touch the immutable
        # request.POST.
        if review_form.is_bound:
            review_data = review_form.data.copy()
            review_data.pop("confirm_same_person", None)
            # A POST that omitted ssa_member_number (legacy/cached review
            # page) would re-render a BLANK bound input — the key is simply
            # absent from the form data. A follow-up Save Notes/Save
            # Corrections from that page would then post an explicit blank,
            # which the staleness guard cannot recognise as stale (the hidden
            # snapshot matches the stored value), so the blank would be saved
            # as an intentional correction and erase the stored number —
            # letting a later approval create a duplicate member (#1061
            # review). Refill the omitted field from the refreshed stored
            # value; the hidden snapshot falls back to that same value, so
            # the rendered pair stays in sync. An explicitly posted (even if
            # empty) value is left alone — it is a real correction.
            if "ssa_member_number" not in review_data:
                review_data["ssa_member_number"] = application.ssa_member_number or ""
            # Same refill for the FAA certificate number (#1227).
            if "pilot_certificate_number" not in review_data:
                review_data["pilot_certificate_number"] = (
                    application.pilot_certificate_number or ""
                )
            review_form.data = review_data

    # When the application's SSA number already belongs to an existing member,
    # surface that record for comparison (#1061). This data stays on this
    # manager-only page; it is never passed to the public form or status views.
    ssa_conflict_member = None
    if application.status not in ("approved", "rejected"):
        # Returns None for a blank SSA number.
        ssa_conflict_member = find_member_by_ssa_number(application.ssa_member_number)

    # The comparison panel must not expose the existing member's hidden
    # contact fields to read-only directors lacking the privileged-contact
    # permission (#1061 review). Compute per-field visibility here so the
    # template masks what this viewer may not see; "mobile" maps to the
    # "phone" rule (can_view_contact_field supports email/phone/address).
    ssa_contact_visibility = {}
    if ssa_conflict_member is not None:
        ssa_contact_visibility = {
            field: can_view_contact_field(
                request.user,
                ssa_conflict_member,
                "phone" if field == "mobile" else field,
            )
            for field in ("email", "phone", "mobile", "address")
        }

    return render(
        request,
        "members/membership_application_detail.html",
        {
            "application": application,
            "review_form": review_form,
            "can_modify": can_modify,
            "ssa_member_number_snapshot": ssa_member_number_snapshot,
            "pilot_certificate_number_snapshot": pilot_certificate_number_snapshot,
            "ssa_conflict_member": ssa_conflict_member,
            "ssa_contact_visibility": ssa_contact_visibility,
        },
    )


@non_kiosk_member_required
def membership_waitlist(request):
    """
    View/manage the membership waiting list.
    Directors have read-only visibility.
    """

    # Check read permissions
    if not _can_view_membership_applications(request.user):
        raise PermissionDenied(
            "You do not have permission to view the membership waiting list."
        )

    can_modify = _can_modify_membership_applications(request.user)

    if request.method == "POST":
        if not can_modify:
            raise PermissionDenied(
                "Directors have read-only access to membership waitlist status."
            )

        # Handle waitlist reordering
        action = request.POST.get("action")
        application_id = request.POST.get("application_id")

        if action and application_id:
            try:
                application = get_object_or_404(
                    MembershipApplication,
                    application_id=application_id,
                    status="waitlisted",
                )

                if (
                    action == "move_up"
                    and application.waitlist_position
                    and application.waitlist_position > 1
                ):
                    # Swap with the application above
                    with transaction.atomic():
                        above_app = MembershipApplication.objects.filter(
                            status="waitlisted",
                            waitlist_position=application.waitlist_position - 1,
                        ).first()

                        if above_app:
                            # Swap positions
                            temp_pos = application.waitlist_position
                            application.waitlist_position = above_app.waitlist_position
                            above_app.waitlist_position = temp_pos

                            application.save(update_fields=["waitlist_position"])
                            above_app.save(update_fields=["waitlist_position"])

                            messages.success(
                                request,
                                f"Moved {application.full_name} up in the waiting list.",
                            )

                elif action == "move_down" and application.waitlist_position:
                    # Swap with the application below
                    with transaction.atomic():
                        below_app = MembershipApplication.objects.filter(
                            status="waitlisted",
                            waitlist_position=application.waitlist_position + 1,
                        ).first()

                        if below_app:
                            # Swap positions
                            temp_pos = application.waitlist_position
                            application.waitlist_position = below_app.waitlist_position
                            below_app.waitlist_position = temp_pos

                            application.save(update_fields=["waitlist_position"])
                            below_app.save(update_fields=["waitlist_position"])

                            messages.success(
                                request,
                                f"Moved {application.full_name} down in the waiting list.",
                            )

                elif action == "move_to_top" and application.waitlist_position:
                    # Move to position 1, shift everyone else down
                    if application.waitlist_position > 1:
                        with transaction.atomic():
                            old_position = application.waitlist_position
                            # Shift all applications above this one down by 1
                            MembershipApplication.objects.filter(
                                status="waitlisted",
                                waitlist_position__lt=old_position,
                            ).update(
                                waitlist_position=models.F("waitlist_position") + 1
                            )

                            # Move this application to position 1
                            application.waitlist_position = 1
                            application.save(update_fields=["waitlist_position"])

                            messages.success(
                                request,
                                f"Moved {application.full_name} to the top of the waiting list.",
                            )
                    else:
                        messages.info(
                            request,
                            f"{application.full_name} is already at the top of the waiting list.",
                        )

                elif action == "move_to_bottom" and application.waitlist_position:
                    # Move to the last position, shift everyone below up
                    old_position = application.waitlist_position
                    max_position = MembershipApplication.objects.filter(
                        status="waitlisted"
                    ).aggregate(max_pos=models.Max("waitlist_position"))["max_pos"]

                    if max_position and old_position < max_position:
                        with transaction.atomic():
                            # Shift all applications below this one up by 1
                            MembershipApplication.objects.filter(
                                status="waitlisted",
                                waitlist_position__gt=old_position,
                            ).update(
                                waitlist_position=models.F("waitlist_position") - 1
                            )

                            # Move this application to the last position
                            application.waitlist_position = max_position
                            application.save(update_fields=["waitlist_position"])

                            messages.success(
                                request,
                                f"Moved {application.full_name} to the bottom of the waiting list.",
                            )
                    else:
                        messages.info(
                            request,
                            f"{application.full_name} is already at the bottom of the waiting list.",
                        )

            except Exception as e:
                logger.error(f"Error reordering waitlist: {e}")
                messages.error(
                    request, "There was an error reordering the waiting list."
                )

        # Redirect back to waitlist management page
        return redirect("members:membership_waitlist")

    # Get all waitlisted applications in order
    waitlisted_applications = MembershipApplication.objects.filter(
        status="waitlisted"
    ).order_by("waitlist_position")

    return render(
        request,
        "members/membership_waitlist.html",
        {
            "applications": waitlisted_applications,
            "can_modify": can_modify,
        },
    )


@require_http_methods(["GET", "POST"])
def membership_application_status(request, application_id):
    """
    Public status check for membership applications.
    Allows applicants to check their application status without logging in.
    Also allows withdrawal of pending applications via POST.
    """

    application = get_object_or_404(
        MembershipApplication, application_id=application_id
    )

    withdrawal_token = request.POST.get("withdrawal_token") or request.GET.get(
        "withdrawal_token"
    )
    can_request_withdrawal_link = (
        application.status in WITHDRAWABLE_APPLICATION_STATUSES
    )
    can_withdraw = can_request_withdrawal_link and _valid_application_withdrawal_token(
        application, withdrawal_token
    )

    if (
        request.method == "POST"
        and request.POST.get("action") == "request_withdrawal_link"
    ):
        requested_email = request.POST.get("email", "").strip().casefold()
        application_email = (application.email or "").strip().casefold()
        if (
            can_request_withdrawal_link
            and requested_email
            and requested_email == application_email
        ):
            token = _application_withdrawal_token(application)
            status_url = reverse(
                "members:membership_application_status",
                kwargs={"application_id": application.application_id},
            )
            withdrawal_url = request.build_absolute_uri(
                f"{status_url}?{urlencode({'withdrawal_token': token})}"
            )
            try:
                send_mail(
                    subject="Your membership application withdrawal link",
                    message=(
                        "You requested a link to withdraw your membership "
                        "application. Use the link below if you want to withdraw it:\n\n"
                        f"{withdrawal_url}\n\n"
                        "The link expires in 30 days. If you did not request it, "
                        "you can ignore this email."
                    ),
                    from_email=enforce_noreply_from_email(settings.DEFAULT_FROM_EMAIL),
                    recipient_list=[application.email],
                    fail_silently=False,
                )
            except Exception:
                logger.exception(
                    "Failed to send a withdrawal link for membership application %s",
                    application.application_id,
                )

        messages.info(
            request,
            "If the email matches an eligible application, a new withdrawal link "
            "will be sent to the address on file.",
        )
        return redirect(
            "members:membership_application_status",
            application_id=application.application_id,
        )

    # Handle withdrawal request
    if request.method == "POST" and request.POST.get("action") == "withdraw":
        # Only allow withdrawal if application is still pending or under review
        if can_withdraw:
            # Re-check the status under a row lock: a reviewer may have
            # approved or rejected this application between the token being
            # issued and this submission landing.
            with transaction.atomic():
                locked = MembershipApplication.objects.select_for_update().get(
                    pk=application.pk
                )
                if locked.status not in WITHDRAWABLE_APPLICATION_STATUSES:
                    application = locked
                    withdrawn = False
                else:
                    locked.status = "withdrawn"
                    locked.reviewed_at = timezone.now()
                    locked.save(update_fields=["status", "reviewed_at"])
                    # Keep the outer instance in sync for the redirect/log.
                    application.status = locked.status
                    application.reviewed_at = locked.reviewed_at
                    withdrawn = True

            if withdrawn:
                logger.info(
                    f"Application withdrawn by applicant: {application.email} "
                    f"({application.first_name} {application.last_name}) - ID: {application.application_id}"
                )

                # Notify membership managers about the withdrawal
                from .signals import notify_membership_managers_of_withdrawal

                notify_membership_managers_of_withdrawal(application)

                messages.success(
                    request,
                    "Your application has been withdrawn successfully. "
                    "Thank you for your interest in our club.",
                )
            else:
                messages.error(
                    request,
                    "This application is no longer available for withdrawal "
                    "(its status has changed since the link was issued).",
                )
        else:
            messages.error(
                request,
                "This application cannot be withdrawn with the supplied authorization.",
            )

        # Redirect back to status page to prevent re-submission
        return redirect(
            "members:membership_application_status",
            application_id=application.application_id,
        )

    # Basic security - only show limited information
    context = {
        "application": application,
        "status_display": application.get_status_display(),
        "submitted_date": application.submitted_at,
        "applicant_name": application.first_name,  # Only show first name for privacy
        "can_withdraw": can_withdraw,
        "can_request_withdrawal_link": can_request_withdrawal_link,
        "withdrawal_token": withdrawal_token,
    }

    return render(request, "members/membership_application_status.html", context)
