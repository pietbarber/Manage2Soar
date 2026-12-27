"""
Views for Duty Swap Request and Offer functionality.

These views handle the workflow for duty crew members to request coverage
for their scheduled duties and for other members to offer help.
"""

import calendar as _cal_lib
import logging
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.core.mail import EmailMultiAlternatives
from django.db import models, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from members.decorators import active_member_required
from members.models import Member
from members.utils.membership import get_active_membership_statuses
from siteconfig.models import SiteConfiguration
from siteconfig.utils import get_role_title
from utils.email import enforce_noreply_from_email, get_dev_mode_info, send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.url_helpers import get_canonical_url

from .forms import DutySwapOfferForm, DutySwapRequestForm
from .models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyRoleDefinition,
    DutySwapOffer,
    DutySwapRequest,
    MemberBlackout,
    OpsIntent,
)
from .permissions import has_all_swap_requests_access
from .utils.ics import generate_swap_ics
from .utils.role_resolution import RoleResolutionService
from .utils.roles import commercial_duty_enabled, member_is_commercial_pilot

logger = logging.getLogger("duty_roster.views_swap")

SWAP_REMINDER_DAY_OFFSETS = (14, 7, 3, 1)


def get_scheduling_config():
    """Get site config flags for which roles are scheduled."""
    config = SiteConfiguration.objects.first()
    if not config:
        return {
            "INSTRUCTOR": False,
            "TOW": False,
            "DO": False,
            "ADO": False,
        }
    return {
        "INSTRUCTOR": config.schedule_instructors,
        "TOW": config.schedule_tow_pilots,
        "DO": config.schedule_duty_officers,
        "ADO": config.schedule_assistant_duty_officers,
    }


def is_role_scheduled(role):
    """Check if a role is scheduled (swap requests allowed)."""
    return get_scheduling_config().get(role, False)


def get_eligible_members_for_role(role, exclude_member=None, dynamic_role_key=""):
    """Get members who are eligible to fill a specific role."""
    if role == "DYNAMIC" and dynamic_role_key:
        active_statuses = get_active_membership_statuses()
        candidates = Member.objects.filter(membership_status__in=active_statuses)
        if exclude_member:
            candidates = candidates.exclude(pk=exclude_member.pk)

        role_service = RoleResolutionService(
            site_configuration=SiteConfiguration.objects.first()
        )
        eligible_ids = role_service.get_eligible_member_ids(
            dynamic_role_key,
            members_queryset=candidates,
        )
        return Member.objects.filter(id__in=eligible_ids).order_by(
            "last_name", "first_name"
        )

    role_attr_map = {
        "DO": "duty_officer",
        "ADO": "assistant_duty_officer",
        "INSTRUCTOR": "instructor",
        "TOW": "towpilot",
    }
    role_attr = role_attr_map.get(role)

    if not role_attr:
        return Member.objects.none()

    active_statuses = get_active_membership_statuses()
    queryset = Member.objects.filter(
        **{role_attr: True}, membership_status__in=active_statuses
    )

    if exclude_member:
        queryset = queryset.exclude(pk=exclude_member.pk)

    return queryset


# =============================================================================
# SWAP REQUEST VIEWS
# =============================================================================


@active_member_required
def create_swap_request(request, year, month, day, role):
    """Create a new swap request for a specific duty date and role."""
    duty_date = date(year, month, day)
    today = timezone.now().date()
    dynamic_role_key = (
        request.POST.get("dynamic_role_key")
        or request.GET.get("dynamic_role_key")
        or ""
    ).strip()
    dynamic_role_label = ""

    # Validate the role
    if role not in dict(DutySwapRequest.ROLE_CHOICES):
        messages.error(request, "Invalid role specified.")
        return redirect("duty_roster:duty_calendar")

    if role == "DYNAMIC":
        if not dynamic_role_key:
            messages.error(request, "Missing dynamic role key for swap request.")
            return redirect("duty_roster:duty_calendar")
        role_service = RoleResolutionService(
            site_configuration=SiteConfiguration.objects.first()
        )
        enabled_roles = role_service.get_enabled_roles()
        if dynamic_role_key not in enabled_roles:
            messages.error(request, "This dynamic role is not enabled for swapping.")
            return redirect("duty_roster:duty_calendar")
        dynamic_role_label = role_service.get_role_label(dynamic_role_key)

    # Check if this role is scheduled (not ad-hoc)
    if role != "DYNAMIC" and not is_role_scheduled(role):
        role_title = get_role_title(
            {
                "DO": "duty_officer",
                "ADO": "assistant_duty_officer",
                "INSTRUCTOR": "instructor",
                "TOW": "towpilot",
            }.get(role, role)
        )
        messages.error(
            request,
            f"{role_title} is not scheduled ahead of time. "
            "Swap requests are only available for scheduled roles.",
        )
        return redirect("duty_roster:duty_calendar")

    # Validate date is in the future
    if duty_date < today:
        messages.error(request, "Cannot create swap request for past dates.")
        return redirect("duty_roster:duty_calendar")

    # Check if there's an existing open request
    existing = DutySwapRequest.objects.filter(
        requester=request.user,
        original_date=duty_date,
        role=role,
        dynamic_role_key=dynamic_role_key,
        status="open",
    ).first()

    if existing:
        messages.info(request, "You already have an open request for this duty.")
        return redirect("duty_roster:my_swap_requests")

    # Verify the user is actually assigned this role on this date
    assignment = DutyAssignment.objects.filter(date=duty_date).first()
    if assignment:
        if role == "DYNAMIC":
            assigned_row = DutyAssignmentRole.objects.filter(
                assignment=assignment,
                role_key=dynamic_role_key,
                member=request.user,
            ).first()
            if not assigned_row:
                messages.error(
                    request,
                    "You are not assigned this dynamic role on this date.",
                )
                return redirect("duty_roster:duty_calendar")

        role_field_map = {
            "DO": "duty_officer",
            "ADO": "assistant_duty_officer",
            "INSTRUCTOR": "instructor",
            "TOW": "tow_pilot",
        }
        if role != "DYNAMIC":
            role_field = role_field_map.get(role)
            if not role_field:
                messages.error(request, "Invalid role specified.")
                return redirect("duty_roster:duty_calendar")
            assigned_member = getattr(assignment, role_field, None)
            if assigned_member != request.user:
                messages.error(request, "You are not assigned this role on this date.")
                return redirect("duty_roster:duty_calendar")
    else:
        messages.error(request, "No duty assignment exists for this date.")
        return redirect("duty_roster:duty_calendar")

    if request.method == "POST":
        form = DutySwapRequestForm(
            request.POST,
            role=role,
            date=duty_date,
            requester=request.user,
            dynamic_role_key=dynamic_role_key,
            dynamic_role_label=dynamic_role_label,
        )
        if form.is_valid():
            swap_request = form.save()

            # Send notification emails
            send_swap_request_notifications(swap_request)

            messages.success(
                request,
                "Your swap request has been created. "
                "Eligible members have been notified.",
            )
            return redirect("duty_roster:my_swap_requests")
    else:
        # Pre-check if this is less than 48 hours out
        days_until = (duty_date - today).days
        initial = {"is_emergency": days_until <= 2}
        form = DutySwapRequestForm(
            role=role,
            date=duty_date,
            requester=request.user,
            dynamic_role_key=dynamic_role_key,
            dynamic_role_label=dynamic_role_label,
            initial=initial,
        )

    if role == "DYNAMIC":
        role_title = dynamic_role_label or dynamic_role_key
    else:
        role_title = get_role_title(
            {
                "DO": "duty_officer",
                "ADO": "assistant_duty_officer",
                "INSTRUCTOR": "instructor",
                "TOW": "towpilot",
            }.get(role, role)
        )

    context = {
        "form": form,
        "duty_date": duty_date,
        "role": role,
        "dynamic_role_key": dynamic_role_key,
        "role_title": role_title,
        "days_until": (duty_date - today).days,
        # The short-notice warning names who to contact. A club that does not
        # schedule duty officers, or an unfilled slot, leaves nobody in that
        # role for the day; and the requester may be the day's Duty Officer
        # while asking for cover in another role.
        "day_has_duty_officer": assignment.duty_officer_id is not None,
        "requester_is_duty_officer": assignment.duty_officer_id == request.user.pk,
    }
    return render(request, "duty_roster/swap/create_request.html", context)


@active_member_required
def my_swap_requests(request):
    """View all swap requests created by the current user."""
    member = request.user
    today = timezone.now().date()

    # Get all requests by this user
    open_requests = DutySwapRequest.objects.filter(
        requester=member, status="open"
    ).prefetch_related("offers", "offers__offered_by")

    # Get past/resolved requests
    resolved_requests = DutySwapRequest.objects.filter(requester=member).exclude(
        status="open"
    )[:10]

    # Compute current blackout conflicts on offers so warnings reflect
    # blackout records as of page load, not the persisted stale field.
    blackout_dates = set(
        MemberBlackout.objects.filter(member=member).values_list("date", flat=True)
    )
    for req in open_requests:
        for offer in req.offers.all():
            offer.has_blackout_conflict = (
                offer.offer_type == "swap"
                and offer.proposed_swap_date in blackout_dates
            )

    context = {
        "open_requests": open_requests,
        "resolved_requests": resolved_requests,
        "today": today,
    }
    return render(request, "duty_roster/swap/my_requests.html", context)


@active_member_required
def open_swap_requests(request):
    """View all open swap requests that the user could help with."""
    member = request.user
    today = timezone.now().date()

    # Get open requests from other members
    # Exclude requests the user has already answered. An auto-declined offer
    # on an open request was closed for them (Issue #1258), so it does not
    # count: they may offer again, as make_offer() allows.
    answered_request_ids = (
        DutySwapOffer.objects.filter(offered_by=member)
        .exclude(status="auto_declined")
        .values("swap_request_id")
    )
    open_requests = (
        DutySwapRequest.objects.filter(status="open", original_date__gte=today)
        .exclude(requester=member)
        .exclude(pk__in=answered_request_ids)
        .prefetch_related("offers")
        .select_related("requester")
    )

    # If direct request, only show to the target member.
    open_requests = open_requests.filter(
        models.Q(request_type="general") | models.Q(direct_request_to=member)
    )

    # Filter to roles the user is qualified for
    qualified_roles = []
    if member.instructor:
        qualified_roles.append("INSTRUCTOR")
    if member.towpilot:
        qualified_roles.append("TOW")
    if member.duty_officer:
        qualified_roles.append("DO")
    if member.assistant_duty_officer:
        qualified_roles.append("ADO")

    static_open_requests = (
        open_requests.filter(role__in=qualified_roles)
        if qualified_roles
        else open_requests.none()
    )

    dynamic_requests = list(open_requests.filter(role="DYNAMIC"))
    dynamic_role_keys = {
        req.dynamic_role_key for req in dynamic_requests if req.dynamic_role_key
    }
    eligible_dynamic_role_keys = set()
    if dynamic_role_keys:
        role_service = RoleResolutionService(
            site_configuration=SiteConfiguration.objects.first()
        )
        member_queryset = Member.objects.filter(pk=member.pk)
        eligible_dynamic_role_keys = {
            role_key
            for role_key in dynamic_role_keys
            if member.pk
            in role_service.get_eligible_member_ids(
                role_key,
                members_queryset=member_queryset,
            )
        }

    dynamic_open_requests = [
        req
        for req in dynamic_requests
        if req.dynamic_role_key in eligible_dynamic_role_keys
    ]

    open_requests = sorted(
        list(static_open_requests) + dynamic_open_requests,
        key=lambda req: (req.original_date, req.pk),
    )

    # -----------------------------------------------------------------------
    # Volunteer Opportunities (issue #693)
    # Aggregate roster holes + surge needs for the current and next calendar
    # month so members have a single place to see where they can help out.
    # -----------------------------------------------------------------------
    volunteer_opportunities = _build_volunteer_opportunities(member, today)

    context = {
        "open_requests": open_requests,
        "today": today,
        "volunteer_opportunities": volunteer_opportunities,
    }
    return render(request, "duty_roster/swap/open_requests.html", context)


def _end_of_next_month(today):
    """Return the last day of the month following *today*'s month."""
    next_month = today.month % 12 + 1
    next_year = today.year + (1 if today.month == 12 else 0)
    return date(next_year, next_month, _cal_lib.monthrange(next_year, next_month)[1])


def _build_volunteer_opportunities(member, today):
    """
    Return a list of volunteer opportunity dicts for the current + next
    calendar month (issue #693).

    Each entry describes a single actionable slot:
      - date          – the duty date
      - role_label    – human-readable role name
      - kind          – 'hole' (unfilled primary) or 'surge' (extra crew needed)
      - volunteer_url – direct URL for the volunteer action
      - assignment    – DutyAssignment object for extra context

    Only includes opportunities the requesting *member* is qualified for.
    """
    from collections import defaultdict

    from django.db.models import Count
    from django.urls import reverse

    from .models import InstructionSlot

    window_end = _end_of_next_month(today)
    config = SiteConfiguration.objects.first()
    if not config:
        return []

    # Surge thresholds (mirrors get_surge_thresholds in views.py)
    tow_surge_threshold = getattr(config, "tow_surge_threshold", 6)
    instruction_surge_threshold = getattr(config, "instruction_surge_threshold", 4)

    # All assignments in the window (scheduled + ad-hoc), with crew fields loaded
    window_assignments = (
        DutyAssignment.objects.filter(date__range=(today, window_end))
        .select_related(
            "instructor",
            "tow_pilot",
            "duty_officer",
            "assistant_duty_officer",
            "surge_instructor",
            "surge_tow_pilot",
            "commercial_pilot",
        )
        .order_by("date")
    )

    # Instruction-request counts per date (proxy for surge-instructor demand)
    instruction_counts = defaultdict(int)
    for row in (
        InstructionSlot.objects.filter(assignment__date__range=(today, window_end))
        .exclude(status="cancelled")
        .values("assignment__date")
        .annotate(_c=Count("id"))
    ):
        instruction_counts[row["assignment__date"]] += row["_c"]

    # Tow-intent counts per date (club or private activities)
    tow_counts = defaultdict(int)
    for intent in OpsIntent.objects.filter(date__range=(today, window_end)):
        if "club" in (intent.available_as or []) or "private" in (
            intent.available_as or []
        ):
            tow_counts[intent.date] += 1

    role_label = {
        "instructor": getattr(config, "instructor_title", None) or "Instructor",
        "tow_pilot": getattr(config, "towpilot_title", None) or "Tow Pilot",
        "duty_officer": getattr(config, "duty_officer_title", None) or "Duty Officer",
        "assistant_duty_officer": (
            getattr(config, "assistant_duty_officer_title", None)
            or "Assistant Duty Officer"
        ),
        "commercial_pilot": (
            getattr(config, "commercial_pilot_title", None) or "Commercial Pilot"
        ),
        "surge_instructor": (
            getattr(config, "surge_instructor_title", None) or "Surge Instructor"
        ),
        "surge_tow_pilot": (
            getattr(config, "surge_towpilot_title", None) or "Surge Tow Pilot"
        ),
    }

    opportunities = []

    for assignment in window_assignments:
        d = assignment.date

        # --- Primary hole opportunities (volunteer_fill_role) ---------------
        if assignment.is_scheduled:
            if (
                not assignment.instructor
                and member.instructor
                # Prevent double-booking: instructors can't also tow the same day
                and member.id != assignment.tow_pilot_id
            ):
                opportunities.append(
                    {
                        "date": d,
                        "role_label": role_label["instructor"],
                        "kind": "hole",
                        "volunteer_url": reverse(
                            "duty_roster:volunteer_fill_role",
                            kwargs={
                                "assignment_id": assignment.id,
                                "role": "instructor",
                            },
                        ),
                        "assignment": assignment,
                    }
                )
            if (
                not assignment.tow_pilot
                and member.towpilot
                # Prevent double-booking: tow pilots can't also instruct the same day
                and member.id != assignment.instructor_id
            ):
                opportunities.append(
                    {
                        "date": d,
                        "role_label": role_label["tow_pilot"],
                        "kind": "hole",
                        "volunteer_url": reverse(
                            "duty_roster:volunteer_fill_role",
                            kwargs={
                                "assignment_id": assignment.id,
                                "role": "tow_pilot",
                            },
                        ),
                        "assignment": assignment,
                    }
                )
            if not assignment.duty_officer and member.duty_officer:
                opportunities.append(
                    {
                        "date": d,
                        "role_label": role_label["duty_officer"],
                        "kind": "hole",
                        "volunteer_url": reverse(
                            "duty_roster:volunteer_fill_role",
                            kwargs={
                                "assignment_id": assignment.id,
                                "role": "duty_officer",
                            },
                        ),
                        "assignment": assignment,
                    }
                )
            if not assignment.assistant_duty_officer and member.assistant_duty_officer:
                opportunities.append(
                    {
                        "date": d,
                        "role_label": role_label["assistant_duty_officer"],
                        "kind": "hole",
                        "volunteer_url": reverse(
                            "duty_roster:volunteer_fill_role",
                            kwargs={
                                "assignment_id": assignment.id,
                                "role": "assistant_duty_officer",
                            },
                        ),
                        "assignment": assignment,
                    }
                )
            # Issue #1129: only offer the commercial-pilot hole on clubs that
            # both enable commercial rides and schedule commercial pilots
            # (PR #1121 un-gated this while fixing #1120).
            if (
                not assignment.commercial_pilot
                and member_is_commercial_pilot(member)
                and commercial_duty_enabled(config)
            ):
                opportunities.append(
                    {
                        "date": d,
                        "role_label": role_label["commercial_pilot"],
                        "kind": "hole",
                        "volunteer_url": reverse(
                            "duty_roster:volunteer_fill_role",
                            kwargs={
                                "assignment_id": assignment.id,
                                "role": "commercial_pilot",
                            },
                        ),
                        "assignment": assignment,
                    }
                )

        # --- Surge opportunities ---------------------------------------------
        # Surge instructor: primary slot filled, surge slot empty, demand high
        if (
            assignment.instructor_id is not None
            and assignment.surge_instructor_id is None
            and instruction_counts[d] >= instruction_surge_threshold
            and member.instructor
            and member.id != assignment.instructor_id
        ):
            opportunities.append(
                {
                    "date": d,
                    "role_label": role_label["surge_instructor"],
                    "kind": "surge",
                    "volunteer_url": reverse(
                        "duty_roster:volunteer_surge_instructor",
                        kwargs={"assignment_id": assignment.id},
                    ),
                    "assignment": assignment,
                }
            )

        # Surge tow pilot: primary slot filled, surge slot empty, demand high
        if (
            assignment.tow_pilot_id is not None
            and assignment.surge_tow_pilot_id is None
            and tow_counts[d] >= tow_surge_threshold
            and member.towpilot
            and member.id != assignment.tow_pilot_id
        ):
            opportunities.append(
                {
                    "date": d,
                    "role_label": role_label["surge_tow_pilot"],
                    "kind": "surge",
                    "volunteer_url": reverse(
                        "duty_roster:volunteer_surge_tow_pilot",
                        kwargs={"assignment_id": assignment.id},
                    ),
                    "assignment": assignment,
                }
            )

    return opportunities


@active_member_required
def swap_request_detail(request, request_id):
    """View details of a specific swap request."""
    swap_request = get_object_or_404(
        DutySwapRequest.objects.prefetch_related("offers__offered_by"), pk=request_id
    )
    member = request.user

    # Check if user can view this request
    is_requester = swap_request.requester == member
    is_offerer = swap_request.offers.filter(offered_by=member).exists()
    # Mirrors make_offer(): an auto-declined offer does not block a new one.
    has_live_offer = (
        swap_request.offers.filter(offered_by=member)
        .exclude(status="auto_declined")
        .exists()
    )
    eligible_members = get_eligible_members_for_role(
        swap_request.role,
        exclude_member=swap_request.requester,
        dynamic_role_key=swap_request.dynamic_role_key,
    )
    is_eligible = eligible_members.filter(pk=member.pk).exists()
    is_target = swap_request.direct_request_to == member

    if (
        not is_requester
        and not is_offerer
        and not is_eligible
        and not is_target
        and not has_all_swap_requests_access(member)
    ):
        messages.error(request, "You don't have permission to view this request.")
        return redirect("duty_roster:duty_calendar")

    # Compute current blackout conflicts (requester's blackouts) on the offer
    # instances the template renders. The persisted is_blackout_conflict field
    # reflects the state when the offer was saved and can be stale.
    candidate_dates = [
        offer.proposed_swap_date
        for offer in swap_request.offers.all()
        if offer.offer_type == "swap" and offer.proposed_swap_date
    ]
    blackout_dates = set(
        MemberBlackout.objects.filter(
            member=swap_request.requester, date__in=candidate_dates
        ).values_list("date", flat=True)
    )
    for offer in swap_request.offers.all():
        offer.has_blackout_conflict = (
            offer.offer_type == "swap" and offer.proposed_swap_date in blackout_dates
        )

    context = {
        "swap_request": swap_request,
        "is_requester": is_requester,
        "is_offerer": is_offerer,
        "is_eligible": is_eligible,
        "can_make_offer": is_eligible
        and not has_live_offer
        and swap_request.status == "open",
        "today": timezone.now().date(),
    }
    return render(request, "duty_roster/swap/request_detail.html", context)


@active_member_required
@require_POST
def cancel_swap_request(request, request_id):
    """Cancel an open swap request."""
    swap_request = get_object_or_404(DutySwapRequest, pk=request_id)

    if swap_request.requester != request.user:
        return HttpResponseForbidden("You can only cancel your own requests.")

    if swap_request.status != "open":
        messages.error(request, "This request is no longer open.")
        return redirect("duty_roster:my_swap_requests")

    with transaction.atomic():
        swap_request.status = "cancelled"
        swap_request.save()

        # Notify all offerers
        for offer in swap_request.offers.filter(status="pending"):
            offer.status = "declined"
            offer.responded_at = timezone.now()
            offer.save()

        send_request_cancelled_notifications(swap_request)

    messages.success(request, "Your swap request has been cancelled.")
    return redirect("duty_roster:my_swap_requests")


@active_member_required
@require_POST
def convert_to_general(request, request_id):
    """Convert a direct request to a general broadcast."""
    swap_request = get_object_or_404(DutySwapRequest, pk=request_id)

    if swap_request.requester != request.user:
        return HttpResponseForbidden("You can only modify your own requests.")

    if swap_request.status != "open":
        messages.error(request, "This request is no longer open.")
        return redirect("duty_roster:my_swap_requests")

    if swap_request.request_type != "direct":
        messages.info(request, "This request is already a general broadcast.")
        return redirect("duty_roster:swap_request_detail", request_id=request_id)

    swap_request.request_type = "general"
    swap_request.direct_request_to = None
    swap_request.save()

    # Send notifications to all eligible members
    send_swap_request_notifications(swap_request)

    messages.success(
        request,
        "Your request has been converted to a general broadcast. "
        "All eligible members have been notified.",
    )
    return redirect("duty_roster:swap_request_detail", request_id=request_id)


# =============================================================================
# SWAP OFFER VIEWS
# =============================================================================


@active_member_required
def make_offer(request, request_id):
    """Make an offer to help with a swap request."""
    swap_request = get_object_or_404(DutySwapRequest, pk=request_id)
    member = request.user

    if swap_request.status != "open":
        messages.error(request, "This request is no longer accepting offers.")
        return redirect("duty_roster:open_swap_requests")

    if swap_request.requester == member:
        messages.error(request, "You cannot make an offer on your own request.")
        return redirect("duty_roster:my_swap_requests")

    # Check if user already made an offer. An auto-declined offer on a request
    # that is still open was closed for them (Issue #1258: the day they
    # proposed was removed or reassigned), so they may offer again.
    existing_offer = (
        swap_request.offers.filter(offered_by=member)
        .exclude(status="auto_declined")
        .first()
    )
    if existing_offer:
        messages.info(request, "You have already made an offer for this request.")
        return redirect("duty_roster:swap_request_detail", request_id=request_id)

    # Check if user is eligible for this role
    eligible_members = get_eligible_members_for_role(
        swap_request.role,
        exclude_member=swap_request.requester,
        dynamic_role_key=swap_request.dynamic_role_key,
    )
    if not eligible_members.filter(pk=member.pk).exists():
        messages.error(request, "You are not qualified for this role.")
        return redirect("duty_roster:open_swap_requests")

    if request.method == "POST":
        form = DutySwapOfferForm(
            request.POST, swap_request=swap_request, offered_by=member
        )
        if form.is_valid():
            offer = form.save()

            # A pure cover offer does not require requester acknowledgement.
            if offer.offer_type == "cover" and not offer.proposed_swap_date:
                accepted = _accept_offer_and_finalize(swap_request, offer)
                if accepted:
                    messages.success(
                        request,
                        "Your cover offer was accepted automatically. "
                        "The duty assignment has been updated.",
                    )
                else:
                    messages.info(
                        request,
                        "This request was just fulfilled by another offer. "
                        "Your offer was not applied.",
                    )
            else:
                # Notify requester for offers that still need a decision.
                send_offer_made_notification(offer)
                messages.success(
                    request,
                    f"Your offer has been sent to {swap_request.requester.first_name}!",
                )
            return redirect("duty_roster:swap_request_detail", request_id=request_id)
    else:
        form = DutySwapOfferForm(swap_request=swap_request, offered_by=member)

    context = {
        "form": form,
        "swap_request": swap_request,
    }
    return render(request, "duty_roster/swap/make_offer.html", context)


STALE_OFFER_DAY_REMOVED = "was removed"
STALE_OFFER_DAY_REASSIGNED = "is no longer held by the offerer"

LEGACY_SWAP_ROLE_FIELDS = {
    "DO": "duty_officer",
    "ADO": "assistant_duty_officer",
    "INSTRUCTOR": "instructor",
    "TOW": "tow_pilot",
}


def _stale_swap_offer_reason(swap_request, offer):
    """Return why a swap offer can no longer be honoured, or "" if it can.

    The offer form only lets a member propose a day on which they hold the
    requested role. This re-checks that at accept time, locking the day's
    row so a removal in another transaction is seen before we proceed.
    Call inside a transaction.
    """
    if offer.offer_type != "swap" or not offer.proposed_swap_date:
        return ""

    proposed_assignment = (
        DutyAssignment.objects.select_for_update()
        .filter(date=offer.proposed_swap_date)
        .first()
    )
    if proposed_assignment is None:
        return STALE_OFFER_DAY_REMOVED

    if swap_request.role == "DYNAMIC":
        if not swap_request.dynamic_role_key:
            # update_duty_assignments() reports this case itself.
            return ""
        holds_role = DutyAssignmentRole.objects.filter(
            assignment=proposed_assignment,
            role_key=swap_request.dynamic_role_key,
            member_id=offer.offered_by_id,
        ).exists()
    else:
        field_name = LEGACY_SWAP_ROLE_FIELDS.get(swap_request.role)
        if not field_name:
            return ""
        holds_role = (
            getattr(proposed_assignment, f"{field_name}_id") == offer.offered_by_id
        )
    return "" if holds_role else STALE_OFFER_DAY_REASSIGNED


def _accept_offer_and_finalize(swap_request, offer):
    """Accept an offer, fulfill the request, and queue notifications post-commit."""
    with transaction.atomic():
        locked_request = DutySwapRequest.objects.select_for_update().get(
            pk=swap_request.pk
        )
        locked_offer = DutySwapOffer.objects.select_for_update().get(pk=offer.pk)
        now = timezone.now()

        # Abort if another transaction already fulfilled this request.
        if (
            locked_request.status != "open"
            or locked_request.accepted_offer_id is not None
            or locked_offer.status != "pending"
        ):
            if locked_offer.status == "pending":
                locked_offer.status = "auto_declined"
                locked_offer.responded_at = now
                locked_offer.save(update_fields=["status", "responded_at"])
            return False

        # Issue #1258: a swap offer names the day it proposes by date only,
        # so that day can be removed or reassigned while the offer is
        # pending. Decline the offer rather than let update_duty_assignments()
        # re-create the day or overwrite whoever now holds the duty.
        stale_reason = _stale_swap_offer_reason(locked_request, locked_offer)
        if stale_reason:
            locked_offer.status = "auto_declined"
            locked_offer.responded_at = now
            locked_offer.save(update_fields=["status", "responded_at"])
            logger.warning(
                "Declined swap offer %s on accept: proposed day %s %s",
                locked_offer.pk,
                locked_offer.proposed_swap_date,
                stale_reason,
            )
            stale_offer_id = locked_offer.pk
            day_removed = stale_reason == STALE_OFFER_DAY_REMOVED

            def _notify_stale_offer_after_commit():
                from .signals import notify_stale_swap_offer

                stale_offer = (
                    DutySwapOffer.objects.select_related(
                        "offered_by", "swap_request__requester"
                    )
                    .filter(pk=stale_offer_id)
                    .first()
                )
                if stale_offer is not None:
                    notify_stale_swap_offer(stale_offer, day_removed=day_removed)

            transaction.on_commit(_notify_stale_offer_after_commit)
            offer.status = locked_offer.status
            offer.responded_at = locked_offer.responded_at
            return False

        # Accept this offer
        locked_offer.status = "accepted"
        locked_offer.responded_at = now
        locked_offer.save(update_fields=["status", "responded_at"])

        # Mark request as fulfilled
        locked_request.status = "fulfilled"
        locked_request.accepted_offer = locked_offer
        locked_request.fulfilled_at = now
        locked_request.save(
            update_fields=["status", "accepted_offer", "fulfilled_at", "updated_at"]
        )

        # Auto-decline other pending offers
        pending_other_offers = locked_request.offers.filter(status="pending").exclude(
            pk=locked_offer.pk
        )
        declined_offer_ids = list(pending_other_offers.values_list("pk", flat=True))
        if declined_offer_ids:
            pending_other_offers.update(status="auto_declined", responded_at=now)

        # Update duty assignments
        update_duty_assignments(locked_request, locked_offer)

        accepted_offer_id = locked_offer.pk

        def _send_notifications_after_commit():
            offers = DutySwapOffer.objects.select_related(
                "swap_request", "offered_by", "swap_request__requester"
            ).filter(pk__in=[accepted_offer_id, *declined_offer_ids])
            offers_by_id = {loaded_offer.pk: loaded_offer for loaded_offer in offers}

            accepted_offer = offers_by_id.get(accepted_offer_id)
            if accepted_offer is not None:
                send_offer_accepted_notifications(accepted_offer)

            for declined_offer_id in declined_offer_ids:
                declined_offer = offers_by_id.get(declined_offer_id)
                if declined_offer is not None:
                    send_offer_declined_notification(declined_offer, auto=True)

        transaction.on_commit(_send_notifications_after_commit)

        # Keep caller instances up to date for downstream messages.
        offer.status = locked_offer.status
        offer.responded_at = locked_offer.responded_at
        swap_request.status = locked_request.status
        swap_request.accepted_offer = locked_request.accepted_offer
        swap_request.fulfilled_at = locked_request.fulfilled_at

        return True


@active_member_required
@require_POST
def accept_offer(request, offer_id):
    """Accept an offer - completes the swap/cover."""
    offer = get_object_or_404(DutySwapOffer, pk=offer_id)
    swap_request = offer.swap_request

    if swap_request.requester != request.user:
        return HttpResponseForbidden("You can only accept offers on your own requests.")

    if swap_request.status != "open":
        messages.error(request, "This request is no longer open.")
        return redirect("duty_roster:my_swap_requests")

    if offer.status != "pending":
        messages.error(request, "This offer is no longer available.")
        return redirect("duty_roster:swap_request_detail", request_id=swap_request.pk)

    accepted = _accept_offer_and_finalize(swap_request, offer)
    if not accepted:
        messages.error(request, "This offer is no longer available.")
        return redirect("duty_roster:swap_request_detail", request_id=swap_request.pk)

    messages.success(
        request,
        f"Swap completed! {offer.offered_by.first_name} will cover your duty "
        f"on {swap_request.original_date.strftime('%B %d')}.",
    )
    return redirect("duty_roster:my_swap_requests")


@active_member_required
@require_POST
def decline_offer(request, offer_id):
    """Decline an offer."""
    offer = get_object_or_404(DutySwapOffer, pk=offer_id)
    swap_request = offer.swap_request

    if swap_request.requester != request.user:
        return HttpResponseForbidden(
            "You can only decline offers on your own requests."
        )

    if offer.status != "pending":
        messages.error(request, "This offer is no longer pending.")
        return redirect("duty_roster:swap_request_detail", request_id=swap_request.pk)

    offer.status = "declined"
    offer.responded_at = timezone.now()
    offer.save()

    send_offer_declined_notification(offer, auto=False)

    messages.success(
        request, f"You have declined {offer.offered_by.first_name}'s offer."
    )
    return redirect("duty_roster:swap_request_detail", request_id=swap_request.pk)


@active_member_required
@require_POST
def decline_swap_request(request, request_id):
    """Decline a swap request (for direct requests only)."""
    swap_request = get_object_or_404(DutySwapRequest, pk=request_id)
    member = request.user

    # Only the target of a direct request can decline
    if swap_request.direct_request_to != member:
        return HttpResponseForbidden("You can only decline requests sent to you.")

    if swap_request.status != "open":
        messages.error(request, "This request is no longer open.")
        return redirect("duty_roster:open_swap_requests")

    # Automatically convert to general request so others can see it
    swap_request.direct_request_to = None
    swap_request.request_type = "general"
    swap_request.save()

    # Notify the requester that this member declined
    send_request_declined_by_member_notification(swap_request, member)

    # Notify all other eligible members about the now-general request
    send_swap_request_notifications(swap_request)

    messages.success(
        request,
        f"You have declined {swap_request.requester.first_name}'s request. "
        "It has been converted to a general request so other members can help.",
    )
    return redirect("duty_roster:open_swap_requests")


@active_member_required
@require_POST
def withdraw_offer(request, offer_id):
    """Withdraw an offer you made."""
    offer = get_object_or_404(DutySwapOffer, pk=offer_id)

    if offer.offered_by != request.user:
        return HttpResponseForbidden("You can only withdraw your own offers.")

    if offer.status != "pending":
        messages.error(request, "This offer is no longer pending.")
        return redirect(
            "duty_roster:swap_request_detail", request_id=offer.swap_request.pk
        )

    offer.status = "withdrawn"
    offer.responded_at = timezone.now()
    offer.save()

    messages.success(request, "Your offer has been withdrawn.")
    return redirect("duty_roster:open_swap_requests")


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def update_duty_assignments(swap_request, offer):
    """Update duty assignments after a swap/cover is accepted."""
    if swap_request.role == "DYNAMIC":
        if not swap_request.dynamic_role_key:
            message = "Missing dynamic_role_key for dynamic swap request"
            logger.error(message)
            raise ValueError(message)

        original_assignment = DutyAssignment.objects.filter(
            date=swap_request.original_date
        ).first()
        if not original_assignment:
            message = "Missing original assignment for dynamic swap request"
            logger.error(message)
            raise ValueError(message)

        role_definition = DutyRoleDefinition.objects.filter(
            key=swap_request.dynamic_role_key,
            site_configuration=SiteConfiguration.objects.first(),
            is_active=True,
        ).first()

        resolved_legacy_role_key = (
            role_definition.legacy_role_key if role_definition else ""
        )
        resolved_shift_code = role_definition.shift_code if role_definition else ""

        original_row = DutyAssignmentRole.objects.filter(
            assignment=original_assignment,
            role_key=swap_request.dynamic_role_key,
        ).first()

        if not original_row:
            original_row = DutyAssignmentRole.objects.create(
                assignment=original_assignment,
                role_key=swap_request.dynamic_role_key,
                member=swap_request.requester,
                role_definition=role_definition,
                legacy_role_key=resolved_legacy_role_key,
                shift_code=resolved_shift_code,
            )
        else:
            if original_row.role_definition is None and role_definition is not None:
                original_row.role_definition = role_definition
            if not original_row.legacy_role_key and resolved_legacy_role_key:
                original_row.legacy_role_key = resolved_legacy_role_key
            if not original_row.shift_code and resolved_shift_code:
                original_row.shift_code = resolved_shift_code

        original_row.member = offer.offered_by
        original_row.save()

        original_legacy_role_key = (
            original_row.legacy_role_key or resolved_legacy_role_key
        )
        if original_legacy_role_key:
            legacy_field_name = DutyAssignment.LEGACY_ROLE_TO_FIELD.get(
                original_legacy_role_key
            )
            if legacy_field_name:
                setattr(original_assignment, legacy_field_name, offer.offered_by)
                original_assignment.save(update_fields=[legacy_field_name])

        if offer.offer_type == "swap" and offer.proposed_swap_date:
            swap_assignment, _created = DutyAssignment.objects.get_or_create(
                date=offer.proposed_swap_date
            )
            swap_row, _ = DutyAssignmentRole.objects.get_or_create(
                assignment=swap_assignment,
                role_key=swap_request.dynamic_role_key,
                defaults={
                    "member": swap_request.requester,
                    "legacy_role_key": original_legacy_role_key,
                    "shift_code": original_row.shift_code or resolved_shift_code,
                    "role_definition": original_row.role_definition or role_definition,
                },
            )
            swap_row_fields_to_update = []
            if swap_row.member_id != swap_request.requester.id:
                swap_row.member = swap_request.requester
                swap_row_fields_to_update.append("member")

            if not swap_row.legacy_role_key and original_legacy_role_key:
                swap_row.legacy_role_key = original_legacy_role_key
                swap_row_fields_to_update.append("legacy_role_key")

            resolved_swap_shift_code = original_row.shift_code or resolved_shift_code
            if not swap_row.shift_code and resolved_swap_shift_code:
                swap_row.shift_code = resolved_swap_shift_code
                swap_row_fields_to_update.append("shift_code")

            resolved_role_definition = original_row.role_definition or role_definition
            if (
                swap_row.role_definition is None
                and resolved_role_definition is not None
            ):
                swap_row.role_definition = resolved_role_definition
                swap_row_fields_to_update.append("role_definition")

            if swap_row_fields_to_update:
                swap_row.save(update_fields=swap_row_fields_to_update)

            if swap_row.legacy_role_key:
                legacy_field_name = DutyAssignment.LEGACY_ROLE_TO_FIELD.get(
                    swap_row.legacy_role_key
                )
                if legacy_field_name:
                    setattr(swap_assignment, legacy_field_name, swap_request.requester)
                    swap_assignment.save(update_fields=[legacy_field_name])
        return

    role_field_map = {
        "DO": "duty_officer",
        "ADO": "assistant_duty_officer",
        "INSTRUCTOR": "instructor",
        "TOW": "tow_pilot",
    }
    field_name = role_field_map.get(swap_request.role)

    if not field_name:
        logger.error(f"Unknown role: {swap_request.role}")
        return

    # Update original date: offerer takes over
    original_assignment = DutyAssignment.objects.filter(
        date=swap_request.original_date
    ).first()
    if original_assignment:
        setattr(original_assignment, field_name, offer.offered_by)
        original_assignment.save()
        logger.info(
            f"Updated {swap_request.original_date}: {field_name} = {offer.offered_by}"
        )

    # If it's a swap (not just cover), also update the swap date
    if offer.offer_type == "swap" and offer.proposed_swap_date:
        swap_assignment, created = DutyAssignment.objects.get_or_create(
            date=offer.proposed_swap_date
        )
        setattr(swap_assignment, field_name, swap_request.requester)
        swap_assignment.save()
        logger.info(
            f"Updated {offer.proposed_swap_date}: {field_name} = {swap_request.requester}"
        )


# =============================================================================
# EMAIL NOTIFICATION FUNCTIONS
# =============================================================================


def get_email_context_base():
    """Get base context for email templates."""
    config = SiteConfiguration.objects.first()
    base_url = get_canonical_url()
    if not config:
        return {
            "club_name": "Soaring Club",
            "club_nickname": "Club",
            "club_logo_url": None,
            "base_url": base_url,
        }
    return {
        "club_name": config.club_name,
        "club_nickname": config.club_nickname,
        "club_logo_url": get_absolute_club_logo_url(config),
        "base_url": base_url,
    }


def get_from_email():
    """Get the from email address for notifications."""
    return getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@example.com")


def get_open_swap_reminder_candidates(today=None, day_offsets=None):
    """Return open swap requests that should receive periodic reminders today."""
    today = today or timezone.now().date()
    offsets = SWAP_REMINDER_DAY_OFFSETS if day_offsets is None else tuple(day_offsets)
    target_dates = [today + timedelta(days=offset) for offset in offsets]

    return (
        DutySwapRequest.objects.filter(
            status="open",
            original_date__gte=today,
            original_date__in=target_dates,
        )
        .select_related("requester", "direct_request_to")
        .order_by("original_date", "pk")
    )


def get_periodic_reminder_recipients(swap_request, rostermeister_ids=None):
    """
    Return de-duplicated reminder recipients for an open swap request.

    Recipient contract (Issue #946):
      - all eligible members for the role,
      - the requester,
      - active rostermeisters.
    """
    active_statuses = get_active_membership_statuses()

    if rostermeister_ids is None:
        rostermeister_ids = Member.objects.filter(
            rostermeister=True,
            is_active=True,
            membership_status__in=active_statuses,
        ).values_list("pk", flat=True)

    if swap_request.request_type == "direct" and swap_request.direct_request_to_id:
        recipient_ids = {swap_request.direct_request_to_id}
    else:
        eligible_members = get_eligible_members_for_role(
            swap_request.role,
            exclude_member=None,
            dynamic_role_key=swap_request.dynamic_role_key,
        )
        recipient_ids = set(eligible_members.values_list("pk", flat=True))
    if swap_request.requester_id:
        recipient_ids.add(swap_request.requester_id)
    recipient_ids.update(rostermeister_ids)

    if not recipient_ids:
        return Member.objects.none()

    return Member.objects.filter(
        pk__in=recipient_ids,
        is_active=True,
        membership_status__in=active_statuses,
    ).order_by("last_name", "first_name")


def send_periodic_open_swap_reminder_notifications(
    today=None,
    day_offsets=None,
    dry_run=False,
):
    """Send periodic reminder emails for open swap requests at configured offsets."""
    today = today or timezone.now().date()
    candidates = list(
        get_open_swap_reminder_candidates(today=today, day_offsets=day_offsets)
    )

    summary = {
        "candidate_count": len(candidates),
        "email_count": 0,
        "request_count": 0,
        "skipped_no_recipients": 0,
    }

    if not candidates:
        return summary

    base_context = get_email_context_base()
    base_url = base_context.get("base_url", "http://localhost:8001")
    active_statuses = get_active_membership_statuses()
    rostermeister_ids = tuple(
        Member.objects.filter(
            rostermeister=True,
            is_active=True,
            membership_status__in=active_statuses,
        ).values_list("pk", flat=True)
    )

    for swap_request in candidates:
        recipients = [
            recipient
            for recipient in get_periodic_reminder_recipients(
                swap_request,
                rostermeister_ids=rostermeister_ids,
            )
            if recipient.email
        ]
        summary["request_count"] += 1

        if not recipients:
            logger.warning(
                "No reminder recipients with email for open swap request %s",
                swap_request.pk,
            )
            summary["skipped_no_recipients"] += 1
            continue

        days_until = (swap_request.original_date - today).days
        role_title = swap_request.get_role_title()
        subject = (
            f"⏰ Reminder ({days_until} day{'s' if days_until != 1 else ''} left): "
            f"{role_title} coverage needed on {swap_request.original_date.strftime('%b %d')}"
        )

        request_path = reverse(
            "duty_roster:swap_request_detail",
            kwargs={"request_id": swap_request.pk},
        )
        request_url = f"{base_url}{request_path}"
        text_message = (
            f"Reminder: {role_title} coverage needed on {swap_request.original_date.isoformat()}.\n"
            f"View details: {request_url}"
        )

        for recipient in recipients:
            recipient_context = {
                **base_context,
                "swap_request": swap_request,
                "recipient": recipient,
                "role_title": role_title,
                "days_until": days_until,
                "request_url": request_url,
                "is_direct_request": swap_request.request_type == "direct",
            }

            if dry_run:
                logger.info(
                    "[DRY RUN] Would send periodic swap reminder for request %s to %s",
                    swap_request.pk,
                    recipient.email,
                )
                summary["email_count"] += 1
                continue

            html_content = render_to_string(
                "duty_roster/emails/swap_reminder_periodic.html",
                recipient_context,
            )
            try:
                delivered_count = send_mail(
                    subject=subject,
                    message=text_message,
                    html_message=html_content,
                    from_email=get_from_email(),
                    recipient_list=[recipient.email],
                    fail_silently=False,
                )
            except Exception:
                logger.exception(
                    "Periodic swap reminder failed for request %s to %s",
                    swap_request.pk,
                    recipient.email,
                )
                continue
            if delivered_count:
                summary["email_count"] += 1
            else:
                logger.warning(
                    "Periodic swap reminder not delivered for request %s to %s",
                    swap_request.pk,
                    recipient.email,
                )

    return summary


def send_swap_request_notifications(swap_request):
    """Send notification emails when a swap request is created."""
    if swap_request.request_type == "direct" and swap_request.direct_request_to:
        # Send only to the specific member
        recipients = [swap_request.direct_request_to]
    else:
        # Send to all eligible members
        recipients = get_eligible_members_for_role(
            swap_request.role,
            exclude_member=swap_request.requester,
            dynamic_role_key=swap_request.dynamic_role_key,
        )

    if not recipients:
        logger.warning(f"No eligible recipients for swap request {swap_request.pk}")
        return

    role_title = swap_request.get_role_title()
    context = get_email_context_base()
    base_url = context.get("base_url", "http://localhost:8001")
    context.update(
        {
            "swap_request": swap_request,
            "role_title": role_title,
            "request_url": f"{base_url}/duty_roster/swap/request/{swap_request.pk}/",
        }
    )

    subject = f"🔄 {swap_request.requester.first_name} needs {role_title} coverage on {swap_request.original_date.strftime('%b %d')}"

    for recipient in recipients:
        if recipient.email:
            # Personalize context for each recipient
            recipient_context = context.copy()
            recipient_context["recipient"] = recipient
            recipient_context["is_direct_request"] = (
                swap_request.request_type == "direct"
            )

            html_content = render_to_string(
                "duty_roster/emails/swap_request_created.html", recipient_context
            )

            send_mail(
                subject=subject,
                message="",  # Plain text fallback
                html_message=html_content,
                from_email=get_from_email(),
                recipient_list=[recipient.email],
                fail_silently=True,
            )
            logger.info(f"Sent swap request notification to {recipient.email}")


def send_offer_made_notification(offer):
    """Notify requester that someone made an offer."""
    swap_request = offer.swap_request

    role_title = swap_request.get_role_title()
    context = get_email_context_base()
    base_url = context.get("base_url", "http://localhost:8001")
    context.update(
        {
            "offer": offer,
            "swap_request": swap_request,
            "role_title": role_title,
            "request_url": f"{base_url}/duty_roster/swap/request/{swap_request.pk}/",
        }
    )

    if offer.offer_type == "swap":
        subject = f"📨 {offer.offered_by.first_name} offers to swap {role_title} duty"
    else:
        subject = (
            f"📨 {offer.offered_by.first_name} offers to cover your {role_title} duty"
        )

    html_content = render_to_string("duty_roster/emails/swap_offer_made.html", context)

    if swap_request.requester.email:
        send_mail(
            subject=subject,
            message="",
            html_message=html_content,
            from_email=get_from_email(),
            recipient_list=[swap_request.requester.email],
            fail_silently=True,
        )
        logger.info(f"Sent offer notification to {swap_request.requester.email}")


def send_offer_accepted_notifications(offer):
    """Notify both parties when an offer is accepted."""
    swap_request = offer.swap_request

    role_title = swap_request.get_role_title()
    is_swap = offer.offer_type == "swap"

    # Check dev mode
    dev_mode, redirect_list = get_dev_mode_info()

    for recipient in [swap_request.requester, offer.offered_by]:
        if not recipient.email:
            continue

        # Determine if this is the original requester or the person who offered
        is_original_requester = recipient == swap_request.requester

        context = get_email_context_base()
        base_url = context.get("base_url", "http://localhost:8001")
        context.update(
            {
                "offer": offer,
                "swap_request": swap_request,
                "role_title": role_title,
                "roster_url": f"{base_url}/duty_roster/duty-calendar/",
                "recipient": recipient,
                "is_swap": is_swap,
            }
        )

        subject = f"✅ {role_title} duty swap confirmed for {swap_request.original_date.strftime('%b %d')}"

        html_content = render_to_string(
            "duty_roster/emails/swap_offer_accepted.html", context
        )

        # Generate ICS attachment for the recipient
        ics_content = generate_swap_ics(
            swap_request,
            for_member=recipient,
            is_original_requester=is_original_requester,
        )

        # Determine date for filename
        if is_original_requester and is_swap and offer.proposed_swap_date:
            ics_date = offer.proposed_swap_date.isoformat()
        elif not is_original_requester:
            ics_date = swap_request.original_date.isoformat()
        else:
            ics_date = swap_request.original_date.isoformat()

        ics_filename = f"duty-{ics_date}-{role_title.lower().replace(' ', '-')}.ics"

        # Create email with ICS attachment
        email = EmailMultiAlternatives(
            subject=subject,
            body="",
            from_email=enforce_noreply_from_email(get_from_email()),
            to=[recipient.email],
        )
        email.attach_alternative(html_content, "text/html")

        # Only attach ICS if there's actual content (e.g., requester in cover scenario gets no new duty)
        if ics_content:
            email.attach(ics_filename, ics_content, "text/calendar")

        # Apply dev mode if enabled
        if dev_mode:
            if redirect_list:
                email.subject = f"[DEV MODE] {subject} (TO: {recipient.email})"
                email.to = redirect_list
            else:
                logger.error(
                    "Dev mode is enabled but redirect_list is empty. Refusing to send real email."
                )
                return  # Don't send ANY emails if dev mode misconfigured

        email.send(fail_silently=True)
        logger.info(f"Sent acceptance notification to {recipient.email}")


def send_offer_declined_notification(offer, auto=False):
    """Notify offerer that their offer was declined (or auto-declined)."""
    swap_request = offer.swap_request

    role_title = swap_request.get_role_title()
    context = get_email_context_base()
    context.update(
        {
            "offer": offer,
            "swap_request": swap_request,
            "role_title": role_title,
            "auto_declined": auto,
        }
    )

    if auto:
        subject = f"ℹ️ {swap_request.requester.first_name} accepted another offer"
    else:
        subject = f"ℹ️ Your {role_title} swap offer was declined"

    html_content = render_to_string(
        "duty_roster/emails/swap_offer_declined.html", context
    )

    if offer.offered_by.email:
        send_mail(
            subject=subject,
            message="",
            html_message=html_content,
            from_email=get_from_email(),
            recipient_list=[offer.offered_by.email],
            fail_silently=True,
        )
        logger.info(f"Sent decline notification to {offer.offered_by.email}")


def send_request_cancelled_notifications(swap_request):
    """Notify all originally notified members that the request was cancelled."""
    # Get the same recipients who were originally notified
    if swap_request.request_type == "direct" and swap_request.direct_request_to:
        # For direct requests, only notify the specific member
        recipients = [swap_request.direct_request_to]
    else:
        # For broadcast requests, notify all eligible members
        recipients = get_eligible_members_for_role(
            swap_request.role,
            exclude_member=swap_request.requester,
            dynamic_role_key=swap_request.dynamic_role_key,
        )

    if not recipients:
        logger.warning(
            f"No recipients to notify for cancelled swap request {swap_request.pk}"
        )
        return

    # Get list of members who made offers (to customize message)
    offerers_ids = set(swap_request.offers.values_list("offered_by_id", flat=True))

    role_title = swap_request.get_role_title()
    context = get_email_context_base()
    subject = f"ℹ️ {swap_request.requester.first_name} cancelled their {role_title} swap request"

    for recipient in recipients:
        if recipient.email:
            # Personalize context for each recipient
            recipient_context = context.copy()
            recipient_context.update(
                {
                    "recipient": recipient,
                    "swap_request": swap_request,
                    "role_title": role_title,
                    "had_offer": recipient.id in offerers_ids,
                }
            )

            html_content = render_to_string(
                "duty_roster/emails/swap_request_cancelled.html", recipient_context
            )

            send_mail(
                subject=subject,
                message="",
                html_message=html_content,
                from_email=get_from_email(),
                recipient_list=[recipient.email],
                fail_silently=True,
            )
            logger.info(
                f"Sent cancellation notification to {recipient.email} (had_offer={recipient.id in offerers_ids})"
            )


def send_request_expired_notifications(swap_request, auto_declined_offers=None):
    """Notify requester and impacted offerers when a request auto-expires."""
    role_title = swap_request.get_role_title()
    context = get_email_context_base()

    requester_context = context.copy()
    requester_context.update(
        {
            "swap_request": swap_request,
            "role_title": role_title,
        }
    )

    requester_subject = (
        f"ℹ️ Your {role_title} swap request for "
        f"{swap_request.original_date.strftime('%b %d')} has expired"
    )

    if swap_request.requester.email:
        requester_html = render_to_string(
            "duty_roster/emails/swap_request_expired_requester.html",
            requester_context,
        )
        send_mail(
            subject=requester_subject,
            message="",
            html_message=requester_html,
            from_email=get_from_email(),
            recipient_list=[swap_request.requester.email],
            fail_silently=True,
        )
        logger.info(
            f"Sent expiry notification to requester {swap_request.requester.email}"
        )

    offers_to_notify = auto_declined_offers or []
    for offer in offers_to_notify:
        if not offer.offered_by.email:
            continue

        offerer_context = context.copy()
        offerer_context.update(
            {
                "swap_request": swap_request,
                "role_title": role_title,
                "offer": offer,
            }
        )
        offerer_subject = (
            f"ℹ️ {swap_request.requester.first_name}'s {role_title} swap request "
            f"for {swap_request.original_date.strftime('%b %d')} has expired"
        )
        offerer_html = render_to_string(
            "duty_roster/emails/swap_request_expired_offerer.html",
            offerer_context,
        )
        send_mail(
            subject=offerer_subject,
            message="",
            html_message=offerer_html,
            from_email=get_from_email(),
            recipient_list=[offer.offered_by.email],
            fail_silently=True,
        )
        logger.info(f"Sent expiry notification to offerer {offer.offered_by.email}")


def send_request_declined_by_member_notification(swap_request, declining_member):
    """Notify requester that a specific member declined their direct request."""

    role_title = swap_request.get_role_title()
    context = get_email_context_base()
    base_url = context.get("base_url", "http://localhost:8001")
    context.update(
        {
            "swap_request": swap_request,
            "role_title": role_title,
            "declining_member": declining_member,
            "request_url": f"{base_url}/duty_roster/swap/request/{swap_request.pk}/",
        }
    )

    subject = f"ℹ️ {declining_member.first_name} declined your {role_title} swap request"

    html_content = render_to_string(
        "duty_roster/emails/swap_request_member_declined.html", context
    )

    if swap_request.requester.email:
        send_mail(
            subject=subject,
            message="",
            html_message=html_content,
            from_email=get_from_email(),
            recipient_list=[swap_request.requester.email],
            fail_silently=True,
        )
        logger.info(
            f"Sent member declined notification to {swap_request.requester.email}"
        )
