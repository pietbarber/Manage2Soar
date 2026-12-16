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
                    # approving/rejecting while this page was open).
                    persisted_status = (
                        MembershipApplication.objects.filter(pk=application.pk)
                        .values_list("status", flat=True)
                        .first()
                    )

                    if review_action == "approve":
                        account_already_exists = bool(
                            application.status == "approved"
                            and application.member_account_id
                        )
                        # Approve the application and create member account
                        member = application.approve_application(
                            reviewed_by=request.user
                        )
                        if not account_already_exists:
                            transaction.on_commit(
                                lambda: _send_account_setup_email_safely(
                                    member, application.application_id
                                )
                            )

                        if account_already_exists:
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
                            # Use the persisted status, not the hidden field
                            # posted by the page: a stale tab on an
                            # already-approved application must not re-send
                            # the account-setup email.
                            account_already_exists = bool(
                                persisted_status == "approved"
                                and application.member_account_id
                            )
                            # The "approve as existing member" button is only
                            # offered while a conflict exists; if the SSA number
                            # was corrected in the meantime, approval falls
                            # through to creating a new member, so pick the
                            # success message accordingly.
                            conflicting_member = find_member_by_ssa_number(
                                application.ssa_member_number
                            )
                            member = application.approve_application(
                                reviewed_by=request.user,
                                confirm_existing_member=True,
                            )
                            # Gate the email on whether THIS call actually
                            # performed the link (the model sets the flag under
                            # the row lock). ``account_already_exists`` comes
                            # from an unlocked pre-read, so two concurrent
                            # reviews of the same pending application would
                            # otherwise both schedule a second setup email.
                            if not account_already_exists and getattr(
                                application, "_member_link_was_new", True
                            ):
                                transaction.on_commit(
                                    lambda: _send_account_setup_email_safely(
                                        member, application.application_id
                                    )
                                )

                            if account_already_exists:
                                messages.success(
                                    request,
                                    f"Application was already approved to existing "
                                    f"member {member} (#{member.pk}).",
                                )
                            elif conflicting_member is None:
                                messages.success(
                                    request,
                                    f"No member record with that SSA number was "
                                    f"found, so a new member account was created "
                                    f"for {application.full_name}. They have been "
                                    f"assigned the status "
                                    f"'{member.membership_status}'. An account "
                                    f"setup email will be attempted after this "
                                    f"change is saved.",
                                )
                            else:
                                messages.success(
                                    request,
                                    f"Application approved as existing member "
                                    f"{member} (#{member.pk}, "
                                    f"'{member.membership_status}'). Their member "
                                    f"number and history are preserved. An account "
                                    f"setup email will be attempted after this "
                                    f"change is saved.",
                                )

                            logger.info(
                                "Application %s approved as existing member %s by %s",
                                application.application_id,
                                member.pk,
                                request.user,
                            )

                    elif review_action == "save_corrections":
                        # Persist reviewer corrections (e.g. a wrong SSA number)
                        # without touching the application status. The form is
                        # hidden for already-reviewed applications; guard
                        # against direct POSTs and stale pages too, using the
                        # persisted status (the posted hidden field is not
                        # trustworthy).
                        if persisted_status in ("approved", "rejected"):
                            messages.error(
                                request,
                                "Corrections cannot be saved: this application "
                                "has already been reviewed.",
                            )
                        else:
                            application.save(
                                update_fields=["admin_notes", "ssa_member_number"]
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
                        application.reject_application(reviewed_by=request.user)
                        messages.success(request, "Application has been rejected.")

                        # TODO: Send rejection email to applicant
                        logger.info(
                            f"Application {application.application_id} rejected by {request.user}"
                        )

                    elif review_action == "need_info":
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
                        # write notes or an SSA correction onto an
                        # already-reviewed application (the posted hidden
                        # status field is not trustworthy).
                        if persisted_status in ("approved", "rejected"):
                            messages.error(
                                request,
                                "Notes cannot be saved: this application "
                                "has already been reviewed.",
                            )
                        else:
                            # Just save the notes and any corrected SSA number
                            # without changing status (form.save(commit=False)
                            # already updated application.admin_notes and
                            # application.ssa_member_number from the submitted
                            # form values).
                            application.save(
                                update_fields=["admin_notes", "ssa_member_number"]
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

    # When the application's SSA number already belongs to an existing member,
    # surface that record for comparison (#1061). This data stays on this
    # manager-only page; it is never passed to the public form or status views.
    ssa_conflict_member = None
    if application.status not in ("approved", "rejected"):
        # Returns None for a blank SSA number.
        ssa_conflict_member = find_member_by_ssa_number(application.ssa_member_number)

    return render(
        request,
        "members/membership_application_detail.html",
        {
            "application": application,
            "review_form": review_form,
            "can_modify": can_modify,
            "ssa_conflict_member": ssa_conflict_member,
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
            application.status = "withdrawn"
            application.reviewed_at = timezone.now()
            application.save()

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
