"""Views for the member directory, profiles, account self-service and visitors.

``members.urls`` routes these, except for the two password-reset classes and
``pydenticon_view``, which ``manage2soar.urls`` routes; ``home`` is not routed,
and the site home page is ``cms.views.homepage``. Membership applications,
kiosk login and the safety report review pages are in ``views_applications``,
``views_kiosk`` and ``views_safety_reports``; submitting a safety report is
here.

Side effects to know about:

- E-mail changes. ``request_email_change`` sends a confirmation message to the
  new address and queues a notice to the current one; if the confirmation
  cannot be sent it clears the pending change and answers 503.
  ``confirm_email_change`` queues a notice to the old address, and
  ``set_password`` queues one after a change. The queued notices use
  ``transaction.on_commit`` with ``robust=True``.
- Safety reports. ``safety_report_submit`` leaves ``reporter`` empty for an
  anonymous report, then e-mails the active members flagged ``safety_officer``
  and creates a ``Notification`` for each. Errors in that step are logged and
  do not fail the request.
- Files. ``tinymce_image_upload`` saves the upload under ``tinymce/`` in
  default storage, and ``pydenticon_view`` generates a missing identicon under
  ``generated_avatars/by-member-id/`` before serving it.
- Visiting pilots. The signup view creates a ``Member`` with
  ``SiteConfiguration.visiting_pilot_status`` and sets ``is_active`` from
  ``visiting_pilot_auto_approve``; the returning-pilot view updates an existing
  one. Both record a ``VisitingPilotVisit`` and can add a ``logsheet.Glider``.
  Member managers are notified by the ``post_save`` receiver in
  ``members.signals`` for a new account, and by a direct call when a returning
  pilot's status is changed.

``get_member_profile_field_policy`` in ``siteconfig.models`` switches the
self-service edits per field (photo, biography, e-mail, password, contact
visibility and emergency contacts); they go ahead only under the ``direct``
policy. ``toggle_redaction`` is a retired endpoint that now only shows a
message.
"""

import base64
import logging
import os
import smtplib
from datetime import date, timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Func, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from cms.models import HomePageContent
from instructors.models import MemberQualification
from members.utils import can_view_contact_field
from members.utils import can_view_personal_info as can_view_personal_info_fn
from members.utils import contact_field_visibility, is_privileged_viewer
from members.utils.kiosk import is_kiosk_session
from members.utils.membership import get_active_membership_statuses
from members.utils.roles import get_member_role_metadata
from members.utils.username import MAX_USERNAME_RETRIES, generate_username
from siteconfig.forms import (
    VisitingPilotLookupForm,
    VisitingPilotReturningUpdateForm,
    VisitingPilotSignupForm,
)
from siteconfig.models import SiteConfiguration, get_member_profile_field_policy
from utils.email import DevModeEmailMultiAlternatives, enforce_noreply_from_email
from utils.url_helpers import build_absolute_url, get_canonical_url

from .decorators import active_member_required, non_kiosk_member_required
from .email_identity import (
    EMAIL_CONFLICT_MESSAGE,
    canonical_email,
    email_matches,
    normalize_email,
    validate_email_available,
)
from .forms import (
    BiographyForm,
    DirectRecipientPasswordResetForm,
    EmergencyContactDeclineForm,
    EmergencyContactForm,
    MemberProfilePhotoForm,
    PasswordResetConfirmForm,
    SafetyReportForm,
    SetPasswordForm,
)
from .models import (
    Badge,
    Biography,
    EmergencyContact,
    Member,
    MemberBadge,
    VisitingPilotVisit,
)
from .utils.avatar_generator import generate_identicon
from .utils.badge_utils import suppress_badge_board_legs, suppress_member_badge_legs
from .utils.vcard_tools import generate_vcard, generate_vcard_qr

logger = logging.getLogger(__name__)


def _visiting_pilot_manager(user):
    return bool(
        user.is_authenticated
        and (
            getattr(user, "duty_officer", False)
            or getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
        )
    )


EMAIL_CHANGE_TOKEN_MAX_AGE = 60 * 60 * 24


def _send_account_security_email(recipient, subject, body):
    if not recipient:
        return
    DevModeEmailMultiAlternatives(
        subject=subject,
        body=body,
        from_email=enforce_noreply_from_email(settings.DEFAULT_FROM_EMAIL),
        to=[recipient],
    ).send()


try:
    from notifications.models import Notification
except ImportError:
    # Notifications app may be optional in some deployments; if it's not
    # available, fall back to None and make notification-related code
    # guarded by checks for Notification is not None.
    Notification = None

#########################
# member_list() View

# Renders a list of all members, typically grouped or filtered by membership status
# or role (e.g., instructor, tow pilot, director). Intended for logged-in users.

# Can be used to browse, link to member profiles, or assign operational roles.


@active_member_required
def member_list(request):
    # Build status options from configured membership statuses.
    status_options = [value for value, _label in Member.get_membership_status_choices()]
    status_options_set = set(status_options)
    status_options_lower_map = {status.lower(): status for status in status_options}
    status_options_compact_map = {
        status.lower().replace("-", "").replace(" ", ""): status
        for status in status_options
    }
    active_statuses = set(get_active_membership_statuses())

    raw_statuses = request.GET.getlist("status")
    status_filter_applied = request.GET.get("status_filter_applied") == "1"

    legacy_status_map = {
        "active": [status for status in status_options if status in active_statuses],
        "inactive": (
            [status_options_lower_map["inactive"]]
            if "inactive" in status_options_lower_map
            else [status for status in status_options if status not in active_statuses]
        ),
        "nonmember": (
            [status_options_compact_map["nonmember"]]
            if "nonmember" in status_options_compact_map
            else []
        ),
        "non-member": (
            [status_options_compact_map["nonmember"]]
            if "nonmember" in status_options_compact_map
            else []
        ),
    }

    expanded_statuses = []
    for raw_status in raw_statuses:
        normalized_status = raw_status.strip().lower()
        legacy_values = legacy_status_map.get(normalized_status)
        if legacy_values is not None:
            expanded_statuses.extend(legacy_values)
        else:
            expanded_statuses.append(
                status_options_lower_map.get(
                    normalized_status,
                    status_options_compact_map.get(
                        normalized_status.replace("-", "").replace(" ", ""),
                        raw_status,
                    ),
                )
            )

    # Preserve request order while removing duplicates.
    expanded_statuses = list(dict.fromkeys(expanded_statuses))

    # Default to currently configured active statuses.
    if raw_statuses:
        selected_statuses = [s for s in expanded_statuses if s in status_options_set]
    elif status_filter_applied:
        selected_statuses = []
    else:
        selected_statuses = [s for s in status_options if s in active_statuses]

    if selected_statuses:
        members = Member.objects.filter(membership_status__in=selected_statuses)
    else:
        members = Member.objects.none()

    role_options = get_member_role_metadata()

    role_aliases = {
        "dutyofficer": "duty_officer",
    }
    allowed_role_values = {role["value"] for role in role_options}
    selected_roles = []
    for raw_role in request.GET.getlist("role"):
        normalized_role = role_aliases.get(raw_role, raw_role)
        if normalized_role in allowed_role_values:
            selected_roles.append(normalized_role)
    selected_roles_set = set(selected_roles)

    role_counts = members.aggregate(
        towpilot_count=Count("id", filter=Q(towpilot=True)),
        instructor_count=Count("id", filter=Q(instructor=True)),
        duty_officer_count=Count("id", filter=Q(duty_officer=True)),
        assistant_duty_officer_count=Count("id", filter=Q(assistant_duty_officer=True)),
        director_count=Count("id", filter=Q(director=True)),
        member_manager_count=Count("id", filter=Q(member_manager=True)),
        webmaster_count=Count("id", filter=Q(webmaster=True)),
        secretary_count=Count("id", filter=Q(secretary=True)),
        treasurer_count=Count("id", filter=Q(treasurer=True)),
        rostermeister_count=Count("id", filter=Q(rostermeister=True)),
        safety_officer_count=Count("id", filter=Q(safety_officer=True)),
    )

    filtered_role_options = []
    for role in role_options:
        role_count = role_counts.get(f'{role["field"]}_count', 0)
        if role_count > 0 or role["value"] in selected_roles_set:
            filtered_role_options.append(role)

    for role in role_options:
        if role["value"] in selected_roles_set:
            members = members.filter(**{role["field"]: True})

    members = members.annotate(
        last_name_lower=Func(F("last_name"), function="LOWER")
    ).order_by("last_name_lower", "first_name")

    paginator = Paginator(members, 150)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)
    site_config = SiteConfiguration.objects.first()
    for member in page_obj.object_list:
        member.directory_contact_visibility = {
            field: contact_field_visibility(member, field, site_config)["shared"]
            for field in ("email", "phone", "address")
        }

    return render(
        request,
        "members/member_list.html",
        {
            "page_obj": page_obj,
            "paginator": paginator,
            "members": page_obj.object_list,
            "status_options": status_options,
            "active_statuses": active_statuses,
            "role_options": filtered_role_options,
            "selected_statuses": selected_statuses,
            "selected_roles": selected_roles,
        },
    )


#########################
# member_view() View
# Renders the detail page for a specific member.
# Displays member profile details including roles, contact info, badges,
# QR code, biography, qualifications, and solo/checkride need buttons when applicable.
# Access restricted to active members via @active_member_required.
#
# Arguments:
# - request: the HTTP request object
# - member_id: the primary key of the Member object to display
#
# Context Variables Provided to Template:
# - member: Member instance
# - show_need_buttons: bool indicating whether to display solo/checkride buttons
# - qr_base64: Base64-encoded QR code for vCard download
# - form: MemberProfilePhotoForm instance (if editing own profile) or None
# - is_self: bool, True if the viewer is the member
# - can_edit: bool, True if the user can edit this profile
# - biography: MemberBiography instance or None
# - qualifications: QuerySet of MemberQualification objects
# - today: current date
#
# Raises:
# - Http404 if no Member exists with the given member_id
#########################


@active_member_required
def member_view(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    is_self = request.user == member
    kiosk_session = is_kiosk_session(request)
    can_edit = is_self or request.user.is_superuser

    # Decide whether to show solo/checkride buttons
    show_need_buttons = member.glider_rating not in ("private", "commercial")

    site_config = SiteConfiguration.objects.first()

    # Biography logic
    biography = getattr(member, "biography", None)
    profile_photo_policy = (
        get_member_profile_field_policy("profile_photo", site_config)
        if is_self
        else "disabled"
    )
    biography_policy = (
        get_member_profile_field_policy("biography", site_config)
        if is_self
        else "disabled"
    )
    emergency_contacts_policy = (
        get_member_profile_field_policy("emergency_contacts", site_config)
        if is_self
        else "disabled"
    )

    # Determine whether the requester can view personal info, and generate
    # a QR code accordingly (redacted QR omits contact fields).
    contact_visibility = {
        field: can_view_contact_field(request.user, member, field, site_config)
        for field in ("email", "phone", "address")
    }
    effective_contact_visibility = {
        field: contact_field_visibility(member, field, site_config)["shared"]
        for field in ("email", "phone", "address")
    }
    can_view_personal = can_view_personal_info_fn(request.user, member)
    can_view_policy = (
        is_self
        and get_member_profile_field_policy("contact_visibility", site_config)
        == "direct"
    )
    mask_contact_values = is_privileged_viewer(request.user) and not is_self
    redact_contact_fields = {
        field: mask_contact_values and not effective_contact_visibility[field]
        for field in ("email", "phone", "address")
    }
    qr_png = generate_vcard_qr(
        member,
        include_contact=can_view_personal,
        contact_visibility=contact_visibility,
        site_config=site_config,
    )
    qr_base64 = base64.b64encode(qr_png).decode("utf-8")

    # Compute phone/mobile display values. Use the canonical can_view_personal
    # check (which includes member self, staff, and privileged viewers).
    phone_display = (
        member.phone if member.phone and contact_visibility["phone"] else None
    )
    phone_link = bool(phone_display)

    mobile_display = (
        member.mobile_phone
        if member.mobile_phone and contact_visibility["phone"]
        else None
    )
    mobile_link = bool(mobile_display)

    qualifications = (
        MemberQualification.objects.filter(
            member=member,
            is_qualified=True,
            qualification__is_obsolete=False,
        )
        .select_related("qualification", "instructor")
        .order_by("qualification__code")
    )

    # Filter badges: suppress legs if parent badge has been earned (Issue #560)
    member_badges_qs = (
        MemberBadge.objects.filter(member=member)
        .select_related("badge", "badge__parent_badge")
        .order_by("badge__order")
    )
    member_badges = suppress_member_badge_legs(member_badges_qs)

    if is_self and request.method == "POST":
        if profile_photo_policy != "direct":
            return render(request, "403.html", status=403)
        form = MemberProfilePhotoForm(request.POST, request.FILES, instance=member)
        if form.is_valid():
            form.save()
            messages.success(request, "Profile photo updated.")
            return redirect("members:member_view", member_id=member.pk)
    else:
        form = (
            MemberProfilePhotoForm(instance=member)
            if is_self and profile_photo_policy == "direct"
            else None
        )

    context = {
        "member": member,
        "active_statuses": set(get_active_membership_statuses()),
        "qr_base64": qr_base64,
        "can_view_personal_info": can_view_personal,
        "can_view_email": contact_visibility["email"],
        "can_view_phone": contact_visibility["phone"],
        "can_view_address": contact_visibility["address"],
        "redact_contact_fields": redact_contact_fields,
        "has_staff_redactions": any(redact_contact_fields.values()),
        "can_view_policy": can_view_policy,
        "privacy_sharing": (effective_contact_visibility if can_view_policy else None),
        "privacy_settings": (
            [
                {
                    "field": field,
                    "label": label,
                    "preference": (member.contact_visibility or {}).get(
                        field, "inherit"
                    ),
                    "shared": effective_contact_visibility[field],
                }
                for field, label in (
                    ("email", "Email"),
                    ("phone", "Phone numbers"),
                    ("address", "Postal address"),
                )
            ]
            if can_view_policy
            else None
        ),
        "staff_contact_status": (
            [
                {
                    "label": label,
                    "shared": effective_contact_visibility[field],
                    "source": contact_field_visibility(member, field, site_config)[
                        "source"
                    ],
                }
                for field, label in (
                    ("email", "Email"),
                    ("phone", "Phone"),
                    ("address", "Address"),
                )
            ]
            if not is_self and is_privileged_viewer(request.user)
            else None
        ),
        "form": form,
        "is_self": is_self,
        # Staff retain the existing management path regardless of a member's
        # self-service policy.
        "can_edit": (is_self and biography_policy == "direct")
        or (request.user.is_superuser and not is_self),
        "can_change_password": is_self
        and not kiosk_session
        and get_member_profile_field_policy("password", site_config) == "direct",
        "can_change_email": is_self
        and not kiosk_session
        and get_member_profile_field_policy("email", site_config) == "direct",
        "can_update_emergency_contacts": is_self
        and emergency_contacts_policy == "direct",
        "biography": biography,
        "qualifications": qualifications,
        "member_badges": member_badges,
        "today": date.today(),
        # new flag for template
        "show_need_buttons": show_need_buttons,
        "pilot_certificate_number": member.pilot_certificate_number,
        "private_glider_checkride_date": member.private_glider_checkride_date,
        "phone_display": phone_display,
        "phone_link": phone_link,
        "mobile_display": mobile_display,
        "mobile_link": mobile_link,
    }
    return render(request, "members/member_view.html", context)


@active_member_required
def member_vcard(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    site_config = SiteConfiguration.objects.first()
    visibility = {
        field: can_view_contact_field(request.user, member, field, site_config)
        for field in ("email", "phone", "address")
    }
    response = HttpResponse(
        generate_vcard(member, contact_visibility=visibility, site_config=site_config),
        content_type="text/vcard",
    )
    response["Content-Disposition"] = f'attachment; filename="member-{member.pk}.vcf"'
    return response


@non_kiosk_member_required
@require_http_methods(["POST"])
def request_email_change(request):
    if get_member_profile_field_policy("email") != "direct":
        return render(request, "403.html", status=403)

    new_email = normalize_email(request.POST.get("email", ""))
    max_email_length = Member._meta.get_field("pending_email").max_length
    try:
        new_email = forms.EmailField(max_length=max_email_length).clean(new_email)
        new_email = canonical_email(new_email)
    except ValidationError:
        messages.error(request, "Enter a valid email address.")
        return redirect("members:member_view", member_id=request.user.pk)

    with transaction.atomic():
        member = Member.objects.select_for_update().get(pk=request.user.pk)
        if get_member_profile_field_policy("email") != "direct":
            return render(request, "403.html", status=403)
        if email_matches(Member.objects.filter(pk=member.pk), new_email).exists():
            messages.info(request, "That is already your current email address.")
            return redirect("members:member_view", member_id=member.pk)

        try:
            validate_email_available(
                Member.objects.all(), new_email, exclude_pk=member.pk
            )
        except ValidationError:
            messages.error(request, EMAIL_CONFLICT_MESSAGE)
            return redirect("members:member_view", member_id=member.pk)

        requested_at = timezone.now()
        previous_requested_at = member.pending_email_requested_at
        if previous_requested_at and requested_at <= previous_requested_at:
            requested_at = previous_requested_at + timedelta(microseconds=1)
        member.pending_email = new_email
        member.pending_email_requested_at = requested_at
        member.save(update_fields=["pending_email", "pending_email_requested_at"])
        current_email = member.email
        token = signing.dumps(
            {
                "member_id": member.pk,
                "email": new_email,
                "requested_at": requested_at.isoformat(),
                "current_email": current_email,
                "password_fingerprint": _email_change_password_fingerprint(member),
            },
            salt="members.email-change",
        )
    confirmation_url = build_absolute_url(
        reverse("members:confirm_email_change", args=[token])
    )
    site_config = SiteConfiguration.objects.first()
    context = {
        "site_name": site_config.club_name if site_config else "Manage2Soar",
        "new_email": new_email,
        "confirmation_url": confirmation_url,
    }
    confirmation_message = DevModeEmailMultiAlternatives(
        subject="Confirm your Manage2Soar email address",
        body=render_to_string("members/emails/email_change_confirmation.txt", context),
        from_email=enforce_noreply_from_email(settings.DEFAULT_FROM_EMAIL),
        to=[new_email],
    )
    confirmation_message.attach_alternative(
        render_to_string("members/emails/email_change_confirmation.html", context),
        "text/html",
    )
    security_message = DevModeEmailMultiAlternatives(
        subject="Manage2Soar email change requested",
        body=render_to_string(
            "members/emails/email_change_security_notice.txt", context
        ),
        from_email=enforce_noreply_from_email(settings.DEFAULT_FROM_EMAIL),
        to=[current_email],
    )
    security_message.attach_alternative(
        render_to_string("members/emails/email_change_security_notice.html", context),
        "text/html",
    )
    transaction.on_commit(lambda: security_message.send(), robust=True)

    confirmation_sent = False
    confirmation_error = None
    try:
        confirmation_sent = bool(confirmation_message.send())
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        confirmation_error = exc
        logger.exception(
            "Failed to send email-change confirmation to member %s", member.pk
        )
    if not confirmation_sent:
        if confirmation_error is None:
            logger.error(
                "Email-change confirmation delivery returned no messages for member %s",
                member.pk,
            )
        with transaction.atomic():
            locked_member = Member.objects.select_for_update().get(pk=member.pk)
            if (
                locked_member.pending_email == new_email
                and locked_member.pending_email_requested_at == requested_at
            ):
                locked_member.pending_email = ""
                locked_member.pending_email_requested_at = None
                locked_member.save(
                    update_fields=["pending_email", "pending_email_requested_at"]
                )
        return render(
            request,
            "members/email_change_delivery_failed.html",
            status=503,
        )

    messages.success(request, "A confirmation link was sent to your new email address.")
    return redirect("members:email_change_requested")


def _email_change_password_fingerprint(member):
    return salted_hmac(
        "members.email-change.password-state",
        member.password,
        # Django 5.2 accepts this keyword; newer type stubs omit it.
        algorithm="sha256",  # pyright: ignore[reportCallIssue]
    ).hexdigest()


def _email_change_request_matches(member, data):
    requested_at = member.pending_email_requested_at
    return (
        member.pending_email == data.get("email")
        and requested_at is not None
        and requested_at.isoformat() == data.get("requested_at")
        and member.email == data.get("current_email")
        and _email_change_password_fingerprint(member)
        == data.get("password_fingerprint")
    )


@non_kiosk_member_required
def email_change_requested(request):
    if not request.user.pending_email:
        return redirect("members:member_view", member_id=request.user.pk)

    return render(
        request,
        "members/email_change_requested.html",
        {"pending_email": request.user.pending_email},
    )


@require_http_methods(["GET", "POST"])
def confirm_email_change(request, token):
    try:
        data = signing.loads(
            token, salt="members.email-change", max_age=EMAIL_CHANGE_TOKEN_MAX_AGE
        )
    except signing.BadSignature:
        return render(request, "403.html", status=403)

    member = get_object_or_404(Member, pk=data.get("member_id"))
    if not _email_change_request_matches(member, data):
        return render(request, "403.html", status=403)
    if get_member_profile_field_policy("email") != "direct":
        return render(request, "403.html", status=403)

    if request.method == "GET":
        return render(
            request,
            "members/confirm_email_change.html",
            {"member": member, "pending_email": member.pending_email},
        )

    with transaction.atomic():
        member = Member.objects.select_for_update().get(pk=member.pk)
        if not _email_change_request_matches(member, data):
            return render(request, "403.html", status=403)
        if get_member_profile_field_policy("email") != "direct":
            return render(request, "403.html", status=403)
        old_email = member.email
        member.email = member.pending_email
        member.pending_email = ""
        member.pending_email_requested_at = None
        try:
            # A savepoint lets us report a concurrent email claim after rollback.
            with transaction.atomic():
                member.save(
                    update_fields=[
                        "email",
                        "pending_email",
                        "pending_email_requested_at",
                    ]
                )
        except (ValidationError, IntegrityError) as exc:
            if (
                isinstance(exc, IntegrityError)
                and getattr(
                    getattr(exc.__cause__, "diag", None), "constraint_name", None
                )
                != "member_unique_nonblank_email_ci"
            ):
                raise
            return render(
                request,
                "members/confirm_email_change.html",
                {
                    "member": member,
                    "pending_email": data.get("email"),
                    "email_conflict": EMAIL_CONFLICT_MESSAGE,
                },
                status=409,
            )
    site_config = SiteConfiguration.objects.first()
    context = {
        "site_name": site_config.club_name if site_config else "Manage2Soar",
        "new_email": member.email,
    }
    completion_message = DevModeEmailMultiAlternatives(
        subject="Your Manage2Soar email address changed",
        body=render_to_string("members/emails/email_change_completed.txt", context),
        from_email=enforce_noreply_from_email(settings.DEFAULT_FROM_EMAIL),
        to=[old_email],
    )
    completion_message.attach_alternative(
        render_to_string("members/emails/email_change_completed.html", context),
        "text/html",
    )
    transaction.on_commit(lambda: completion_message.send(), robust=True)
    messages.success(request, "Your email address has been updated.")
    return redirect("members:member_view", member_id=member.id)


@active_member_required
@require_http_methods(["POST"])
def update_contact_visibility(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    if request.user != member:
        return render(request, "403.html", status=403)

    policy = get_member_profile_field_policy("contact_visibility")
    if policy != "direct":
        return render(request, "403.html", status=403)

    contact_visibility = dict(member.contact_visibility or {})
    for field in ("email", "phone", "address"):
        key = f"visibility_{field}"
        if key not in request.POST:
            continue

        preference = request.POST[key]
        if preference not in {"inherit", "share", "hide"}:
            return HttpResponse("Invalid contact visibility choice.", status=400)
        if preference == "inherit":
            contact_visibility.pop(field, None)
        else:
            contact_visibility[field] = preference
    member.contact_visibility = contact_visibility
    member.save(update_fields=["contact_visibility"])
    messages.success(request, "Contact visibility preferences updated.")
    return redirect("members:member_view", member_id=member.id)


@active_member_required
@require_http_methods(["GET", "POST"])
def emergency_contact_edit(request, member_id, contact_id=None):
    member = get_object_or_404(Member, pk=member_id)
    if request.user != member:
        return render(request, "403.html", status=403)

    policy = get_member_profile_field_policy("emergency_contacts")
    if policy != "direct":
        return render(request, "403.html", status=403)

    contact = None
    if contact_id is not None:
        contact = get_object_or_404(EmergencyContact, pk=contact_id, member=member)

    form = EmergencyContactForm(request.POST or None, instance=contact)
    if request.method == "POST" and form.is_valid():
        saved_contact = form.save(commit=False)
        saved_contact.member = member
        saved_contact.save()
        messages.success(request, "Emergency contact saved.")
        return redirect("members:member_view", member_id=member.id)

    return render(
        request,
        "members/emergency_contact_form.html",
        {"form": form, "member": member, "contact": contact},
    )


@active_member_required
@require_http_methods(["GET", "POST"])
def emergency_contact_delete(request, member_id, contact_id):
    with transaction.atomic():
        members = Member.objects.all()
        if request.method == "POST":
            members = members.select_for_update()
        member = get_object_or_404(members, pk=member_id)
        if request.user != member:
            return render(request, "403.html", status=403)

        # Keep the policy check, contact recount, and the delete mutation inside
        # the same transaction that holds the member row lock, so a concurrent
        # delete cannot slip through the "final contact" recount.
        policy = get_member_profile_field_policy("emergency_contacts")
        if policy != "direct":
            return render(request, "403.html", status=403)

        contact = get_object_or_404(EmergencyContact, pk=contact_id, member=member)

        is_last_contact = member.emergency_contacts.count() == 1
        form = (
            EmergencyContactDeclineForm(request.POST or None)
            if is_last_contact
            else None
        )
        if request.method == "POST" and not is_last_contact:
            contact.delete()
            messages.success(request, "Emergency contact removed.")
            return redirect("members:member_view", member_id=member.id)
        if request.method == "POST" and form and form.is_valid():
            contact.delete()
            if member.emergency_contact:
                member.emergency_contact = ""
                member.save(update_fields=["emergency_contact"])
            messages.success(request, "Emergency contact removed.")
            return redirect("members:member_view", member_id=member.id)

    return render(
        request,
        "members/emergency_contact_delete.html",
        {
            "contact": contact,
            "form": form,
            "member": member,
            "is_last_contact": is_last_contact,
        },
    )


@active_member_required
@require_http_methods(["POST"])
def toggle_redaction(request, member_id):
    """Reject the retired full-contact redaction endpoint."""
    member = get_object_or_404(Member, pk=member_id)
    if request.user != member and not request.user.is_superuser:
        return render(request, "403.html", status=403)

    policy = get_member_profile_field_policy("contact_visibility")
    if policy == "request":
        messages.warning(
            request,
            "Changing contact visibility requires approval by a member manager.",
        )
    elif policy != "direct":
        messages.error(
            request,
            "Updating contact visibility is currently disabled by the club.",
        )
    else:
        messages.info(
            request,
            "The full-contact privacy control has been retired. "
            "Use the per-field Contact Privacy settings instead.",
        )
    return redirect("members:member_view", member_id=member.pk)


#########################
# biography_view() View

# Displays the HTML biography of a given member, if one exists.
# Supports optional image uploads and rich text formatting.

# Variables:
# - username: slug used to identify the member
# - member: the Member object matching the username
# - biography: associated Biography model object for the member, if present

# Raises:
# - Http404 if the member or biography does not exist


@active_member_required
def biography_view(request, member_id):
    member = get_object_or_404(Member, pk=member_id)
    biography = Biography.objects.filter(member=member).first() or Biography(
        member=member
    )

    can_edit = request.user == member or request.user.is_superuser
    if request.user == member:
        policy = get_member_profile_field_policy("biography")
        if policy != "direct":
            return render(request, "403.html", status=403)

    if request.method == "POST" and can_edit:
        form = BiographyForm(request.POST, request.FILES, instance=biography)
        if form.is_valid():
            form.save()
            return redirect("members:member_view", member_id=member.pk)
    else:
        form = BiographyForm(instance=biography)

    return render(
        request,
        "members/biography.html",
        {"form": form, "biography": biography, "member": member, "can_edit": can_edit},
    )


#########################
# home() View
#
# Renders the homepage template (home.html). This view handles the root URL ("/")
# and requires no authentication to access. It now also calculates and provides
# the count of pending written tests assigned to the current user as
# 'pending_tests_count' in the template context.
#
# Defined in members/views.py and mapped in the project-wide urls.py:
#     path("", member_views.home, name="home")
#
# Future enhancements may include turning this into a full dashboard,
# displaying pending tests, recent instruction reports, and other user-specific data.


def home(request):
    pending_count = 0
    if request.user.is_authenticated:
        pending_count = request.user.assigned_written_tests.filter(
            completed=False
        ).count()
    # Fetch homepage content (latest)
    homepage_content = HomePageContent.objects.order_by("-updated_at").first()
    return render(
        request,
        "home.html",
        {
            "pending_tests_count": pending_count,
            "homepage_content": homepage_content,
        },
    )


#########################
# set_password() View

# Allows a logged-in user to set or change their password. This is typically
# used when a member is transitioning from OAuth or legacy authentication
# to a Django-managed password.

# Methods:
# - GET: renders a password change form
# - POST: processes the password form and saves the new password

# Variables:
# - form: instance of PasswordChangeForm bound to the logged-in user
# - messages.success: displays a confirmation if the password is successfully changed

# Redirects to home page on success.


@non_kiosk_member_required
def set_password(request):
    member = request.user
    policy = get_member_profile_field_policy("password")
    if policy != "direct":
        return render(request, "403.html", status=403)

    if request.method == "POST":
        form = SetPasswordForm(request.POST)
        if form.is_valid():
            member.set_password(form.cleaned_data["new_password1"])
            member.save(update_fields=["password"])
            transaction.on_commit(
                lambda: _send_account_security_email(
                    member.email,
                    "Your Manage2Soar password changed",
                    "Your Manage2Soar password was changed. If you did not make this "
                    "change, contact a club manager immediately.",
                ),
                robust=True,
            )
            messages.success(request, "Password changed successfully.")
            return redirect("members:member_list")
    else:
        form = SetPasswordForm()
    return render(request, "members/set_password.html", {"form": form})


#########################
# tinymce_image_upload() View

# Handles image uploads via TinyMCE's file picker. Stores images under the
# shared media/tinymce/ prefix; TinyMCE embeds the returned URL in the HTML.

# Methods:
# - POST: accepts an image file uploaded from the TinyMCE editor

# Variables:
# - image: the uploaded file from the POST request
# - fs: Django FileSystemStorage instance targeting the user's biography folder
# - filename: saved filename with a sanitized name
# - url: public URL to the uploaded image

# Returns a JSON response containing the file URL for use in the editor.
# Only accessible to logged-in users.


@active_member_required
@csrf_exempt
def tinymce_image_upload(request):
    # Only accept POSTs with a file named 'file'
    if request.method == "POST" and request.FILES.get("file"):
        f = request.FILES["file"]
        # Save to 'tinymce/<filename>' in the default storage (GCS or local)
        save_path = os.path.join("tinymce", f.name)
        saved_name = default_storage.save(save_path, ContentFile(f.read()))
        # Return the full public URL using default_storage.url() method
        # The club prefix is embedded in the GCS object path (e.g., 'ssc/media/tinymce/filename.jpg'),
        # ensuring the returned URL includes the correct club-specific storage location
        url = default_storage.url(saved_name)
        return JsonResponse({"location": url})

    # For any other request method or missing file, return an error
    return JsonResponse({"error": "Invalid request"}, status=400)


#########################
# badge_board() View

# Displays a public-facing badge leaderboard showing members and their earned badges.
# Members are typically grouped or ranked by the number of badges, categories, or date awarded.

# Only accessible to logged-in users.

# Variables:
# - active_members: queryset of active members used to filter member-badge awards
# - badges: queryset of all badges, with parent_badge selected and memberbadge_set
#           prefetched into badge.filtered_memberbadges (filtered to active_members)
# - Issue #560: Legs are suppressed for members who have earned the parent badge


@active_member_required
def badge_board(request):
    active_statuses = get_active_membership_statuses()
    active_members = Member.objects.filter(membership_status__in=active_statuses)

    # Get all badges with their member awards
    badges = (
        Badge.objects.select_related("parent_badge")
        .prefetch_related(
            Prefetch(
                "memberbadge_set",
                queryset=MemberBadge.objects.filter(member__in=active_members)
                .select_related("member")
                .order_by("member__last_name", "member__first_name"),
                to_attr="filtered_memberbadges",
            )
        )
        .order_by("order")
    )

    # Suppress leg badges for members who have earned the parent badge (Issue #560)
    badges = suppress_badge_board_legs(badges)

    return render(request, "members/badges.html", {"badges": badges})


def pydenticon_view(request, member_id):
    """Serve generated identicon for users without profile photos.

    Note: In production, this endpoint should be served by nginx/Apache or CDN
    rather than Django for better performance and proper handling of ranges/etags.
    """
    member = get_object_or_404(Member, pk=member_id)
    relative_path = os.path.join(
        "generated_avatars", "by-member-id", f"profile_{member.pk}.png"
    )

    try:
        if not default_storage.exists(relative_path):
            generate_identicon(member.username, relative_path)
    except Exception:
        raise Http404("Avatar could not be generated")

    try:
        file_handle = default_storage.open(relative_path, "rb")
    except Exception:
        raise Http404("Avatar not found")

    # Serve the file
    try:
        return FileResponse(
            file_handle,
            content_type="image/png",
            headers={"Cache-Control": "max-age=86400"},  # Cache for 1 day
        )
    except (FileNotFoundError, IOError):
        raise Http404("Avatar not found")


# Visiting Pilot Views


def _validate_visiting_pilot_token(request, token):
    """
    Shared token/config validation for the visiting-pilot QR flow.

    Returns a (config, error_response) tuple. If error_response is not None,
    the calling view should return it immediately.
    """
    config = SiteConfiguration.objects.first()
    if not config:
        logger.warning(
            "SiteConfiguration row is missing. Visiting pilot flow is unavailable."
        )
        return None, render(request, "members/visiting_pilot_disabled.html")
    if not config.visiting_pilot_enabled:
        return None, render(request, "members/visiting_pilot_disabled.html")

    # Validate token to prevent unauthorized access/spam
    if not config.visiting_pilot_token or token != config.visiting_pilot_token:
        logger.warning(f"Invalid or expired visiting pilot token: {token}")
        raise Http404("Invalid or expired signup link")

    return config, None


def visiting_pilot_landing(request, token):
    """
    Entry point reached by scanning the visiting-pilot QR code.

    Lets the visitor choose between "first time here" (goes to the existing
    signup form) and "I've flown here before" (returning-pilot lookup).
    """
    config, error = _validate_visiting_pilot_token(request, token)
    if error:
        return error
    if config is None:
        return render(request, "members/visiting_pilot_disabled.html")

    # Redirect logged-in users - they don't need to sign up as visiting pilots
    if request.user.is_authenticated:
        return render(
            request,
            "members/visiting_pilot_member_redirect.html",
            {"config": config},
        )

    return render(
        request,
        "members/visiting_pilot_landing.html",
        {"config": config, "token": token},
    )


def visiting_pilot_returning_lookup(request, token):
    """
    "Have you flown with us before?" lookup step.

    Looks up an existing Member by exact email match only (never by name) so
    that the shared daily QR token can't be used to browse for or impersonate
    an existing member's record.
    """
    config, error = _validate_visiting_pilot_token(request, token)
    if error:
        return error
    if config is None:
        return render(request, "members/visiting_pilot_disabled.html")

    if request.user.is_authenticated:
        return render(
            request,
            "members/visiting_pilot_member_redirect.html",
            {"config": config},
        )

    # Clear any stale candidate from a previous user/session flow so the
    # confirm step is only reachable after a fresh lookup in this request path.
    request.session.pop("visiting_pilot_candidate_id", None)
    request.session.pop("visiting_pilot_candidate_token", None)

    if request.method == "POST":
        form = VisitingPilotLookupForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]
            matches = list(email_matches(Member.objects.all(), email))
            if len(matches) == 1:
                member = matches[0]
                if member.membership_status in get_active_membership_statuses():
                    # Never let an anonymous visitor edit an already-active
                    # member's record just because they know their email address.
                    messages.warning(
                        request,
                        "That email belongs to an existing active club member. "
                        "For security, please log in to update your own "
                        "information, or check in with the duty officer.",
                    )
                    return render(
                        request,
                        "members/visiting_pilot_returning_lookup.html",
                        {"form": form, "config": config, "token": token},
                    )
                # Store the match server-side (never in the URL) so the confirm
                # step can't be reached by guessing a member id.
                request.session["visiting_pilot_candidate_id"] = member.pk
                request.session["visiting_pilot_candidate_token"] = token
                return redirect("members:visiting_pilot_returning_confirm", token=token)
            elif not matches:
                messages.info(
                    request,
                    "We couldn't find a record with that email address. Please "
                    "register as a first-time visitor instead.",
                )
                return redirect("members:visiting_pilot_signup", token=token)
            else:
                messages.warning(
                    request,
                    "We found more than one record with that email address. "
                    "Please check in with the duty officer for assistance.",
                )
    else:
        form = VisitingPilotLookupForm()

    return render(
        request,
        "members/visiting_pilot_returning_lookup.html",
        {"form": form, "config": config, "token": token},
    )


def visiting_pilot_returning_confirm(request, token):
    """
    Confirm/update contact info and check in again for a returning visiting pilot.

    Only reachable after a successful lookup in the same session (see
    `visiting_pilot_returning_lookup`), never via a guessable URL.
    """
    config, error = _validate_visiting_pilot_token(request, token)
    if error:
        return error
    if config is None:
        return render(request, "members/visiting_pilot_disabled.html")

    if request.user.is_authenticated:
        return render(
            request,
            "members/visiting_pilot_member_redirect.html",
            {"config": config},
        )

    candidate_id = request.session.get("visiting_pilot_candidate_id")
    candidate_token = request.session.get("visiting_pilot_candidate_token")
    if not candidate_id or candidate_token != token:
        messages.warning(request, "Please look up your record again to continue.")
        return redirect("members:visiting_pilot_returning_lookup", token=token)

    member = get_object_or_404(Member, pk=candidate_id)

    # Defense in depth: never let this page edit an already-active member's
    # record, even if their status changed after the lookup step ran.
    if member.membership_status in get_active_membership_statuses():
        del request.session["visiting_pilot_candidate_id"]
        del request.session["visiting_pilot_candidate_token"]
        messages.warning(
            request,
            "That email belongs to an existing active club member. For "
            "security, please log in to update your own information, or "
            "check in with the duty officer.",
        )
        return redirect("members:visiting_pilot_returning_lookup", token=token)

    if request.method == "POST":
        form = VisitingPilotReturningUpdateForm(request.POST, member=member)
        if form.is_valid():
            if config.visiting_pilot_visit_limit_reached(member):
                cap_reached_message = (
                    "You've reached the maximum of "
                    f"{config.visiting_pilot_max_visits_per_year} visiting-pilot "
                    "check-ins allowed this year. Please check in with the duty "
                    "officer for assistance."
                )
                return render(
                    request,
                    "members/visiting_pilot_returning_confirm.html",
                    {
                        "form": form,
                        "config": config,
                        "member": member,
                        "token": token,
                        "cap_reached_message": cap_reached_message,
                    },
                )

            member.phone = form.cleaned_data.get("phone", "")
            member.mobile_phone = form.cleaned_data.get("mobile_phone", "")
            member.address = form.cleaned_data.get("address", "")
            member.city = form.cleaned_data.get("city", "")
            member.state_code = form.cleaned_data.get("state_code") or None
            member.zip_code = form.cleaned_data.get("zip_code", "")
            member.home_club = form.cleaned_data.get("home_club", "")
            if form.cleaned_data.get("ssa_member_number"):
                member.SSA_member_number = form.cleaned_data["ssa_member_number"]
            if form.cleaned_data.get("glider_rating"):
                member.glider_rating = form.cleaned_data["glider_rating"]

            # Never downgrade/clobber an already-active membership - only apply
            # the temporary visiting-pilot status when the member is currently
            # inactive (e.g. lapsed or never-active).
            status_upgraded = False
            if (
                member.membership_status not in get_active_membership_statuses()
                and config.visiting_pilot_status
            ):
                member.membership_status = config.visiting_pilot_status
                member.is_active = config.visiting_pilot_auto_approve
                status_upgraded = True

            try:
                member.save()
            except IntegrityError as exc:
                # The form's SSA duplicate check now uses the same
                # normalization as the unique index, but a concurrent
                # registration or a legacy row variant could still slip
                # past it. Report it on the field instead of 500ing
                # (#1061 review).
                if "ssa_member_number" not in str(exc).lower():
                    raise
                form.add_error(
                    "ssa_member_number",
                    "That SSA member number is already registered to a "
                    "different member. If this is you, contact the duty "
                    "officer for assistance.",
                )
                return render(
                    request,
                    "members/visiting_pilot_returning_confirm.html",
                    {
                        "form": form,
                        "config": config,
                        "member": member,
                        "token": token,
                    },
                )

            glider_created = False
            glider = None
            if all(
                form.cleaned_data.get(field)
                for field in ["glider_n_number", "glider_make", "glider_model"]
            ):
                from logsheet.models import Glider

                try:
                    # N-number is already normalized to uppercase in form validation.
                    # get_or_create (not create) since a returning pilot's glider
                    # may already be registered from a previous visit.
                    glider, created = Glider.objects.get_or_create(
                        n_number=form.cleaned_data["glider_n_number"],
                        defaults={
                            "make": form.cleaned_data["glider_make"],
                            "model": form.cleaned_data["glider_model"],
                            "club_owned": False,
                            "is_active": True,
                            "seats": 1,
                        },
                    )
                    if created:
                        glider_created = True
                        glider.owners.add(member)
                    elif glider.owners.exists() and member not in glider.owners.all():
                        messages.warning(
                            request,
                            f"A glider with N-number {glider.n_number} is already "
                            "registered to a different owner. Your check-in was "
                            "still updated, but the glider was not linked to you.",
                        )
                    elif member not in glider.owners.all():
                        glider.owners.add(member)
                except Exception as e:
                    logger.error(
                        f"Error linking glider for returning visiting pilot {member.email}: "
                        f"{type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    messages.warning(
                        request,
                        "An error occurred while adding your glider. Your check-in "
                        "was still updated, but the glider was not added.",
                    )
                    glider = None

            VisitingPilotVisit.objects.create(member=member)

            del request.session["visiting_pilot_candidate_id"]
            del request.session["visiting_pilot_candidate_token"]

            if status_upgraded:
                from .signals import _notify_member_managers_of_visiting_pilot

                _notify_member_managers_of_visiting_pilot(member, returning=True)

            messages.success(
                request,
                f"Welcome back, {member.first_name}! Your information has been "
                "updated. Please check in with the duty officer.",
            )

            return render(
                request,
                "members/visiting_pilot_success.html",
                {
                    "member": member,
                    "config": config,
                    "auto_approved": member.is_active,
                    "glider": glider if glider_created else None,
                    "returning": True,
                },
            )
    else:
        form = VisitingPilotReturningUpdateForm(
            member=member,
            initial={
                "phone": member.phone,
                "mobile_phone": member.mobile_phone,
                "address": member.address,
                "city": member.city,
                "state_code": member.state_code,
                "zip_code": member.zip_code,
                "ssa_member_number": member.SSA_member_number,
                "glider_rating": member.glider_rating,
                "home_club": member.home_club,
            },
        )

    return render(
        request,
        "members/visiting_pilot_returning_confirm.html",
        {"form": form, "config": config, "member": member, "token": token},
    )


def visiting_pilot_signup(request, token):
    """
    Handle visiting pilot quick signup.
    Public view accessible via QR code with security token.
    Redirects logged-in users away since they're already members.
    """
    config, error = _validate_visiting_pilot_token(request, token)
    if error:
        return error
    if config is None:
        return render(request, "members/visiting_pilot_disabled.html")

    # Redirect logged-in users - they don't need to sign up as visiting pilots
    if request.user.is_authenticated:
        return render(
            request,
            "members/visiting_pilot_member_redirect.html",
            {
                "config": config,
            },
        )

    if request.method == "POST":
        form = VisitingPilotSignupForm(request.POST)
        if form.is_valid():
            try:
                # Create the member account

                # Ensure visiting_pilot_status is set and valid
                if not getattr(config, "visiting_pilot_status", None):
                    logger.error(
                        "SiteConfiguration.visiting_pilot_status is missing. Cannot create visiting pilot account."
                    )
                    messages.error(
                        request,
                        "Visiting pilot status is not configured. Please contact the duty officer or administrator.",
                    )
                    return render(
                        request,
                        "members/visiting_pilot_signup.html",
                        {"form": form, "config": config},
                    )
                member = None
                for _attempt in range(MAX_USERNAME_RETRIES):
                    candidate_username = generate_username(
                        form.cleaned_data["first_name"],
                        form.cleaned_data["last_name"],
                    )
                    try:
                        member = Member.objects.create_user(
                            username=candidate_username,
                            email=form.cleaned_data["email"],
                            first_name=form.cleaned_data["first_name"],
                            last_name=form.cleaned_data["last_name"],
                            phone=form.cleaned_data.get("phone", ""),
                            # Store None rather than "" to avoid a unique-constraint
                            # violation when multiple pilots omit their SSA number.
                            SSA_member_number=form.cleaned_data.get("ssa_member_number")
                            or None,
                            glider_rating=form.cleaned_data.get("glider_rating", ""),
                            home_club=form.cleaned_data.get("home_club", ""),
                            membership_status=config.visiting_pilot_status,
                            # No password set - account cannot be logged in via password until reset
                        )
                        break
                    except IntegrityError as exc:
                        # The SSA duplicate check uses the same normalization
                        # as the unique index, but a concurrent registration
                        # could still slip past it. Report it on the field
                        # instead of 500ing (#1061 review).
                        if "ssa_member_number" in str(exc).lower():
                            form.add_error(
                                "ssa_member_number",
                                "That SSA member number is already registered "
                                "to a different member. If this is you, go "
                                'back and choose "I\'ve flown here before" '
                                "instead of this form.",
                            )
                            return render(
                                request,
                                "members/visiting_pilot_signup.html",
                                {"form": form, "config": config},
                            )
                        # Only retry if this was a username race (the candidate
                        # was claimed between generate_username()'s exists() check
                        # and the INSERT). Any other constraint violation should
                        # propagate immediately.
                        if not Member.objects.filter(
                            username=candidate_username
                        ).exists():
                            raise
                        if _attempt == MAX_USERNAME_RETRIES - 1:
                            raise  # username race, but exhausted retries

                if member is None:
                    raise RuntimeError("Unable to create member after username retries")

                # Mark account as unusable for password login
                member.set_unusable_password()

                # Set additional fields
                member.is_active = config.visiting_pilot_auto_approve
                member.save()

                VisitingPilotVisit.objects.create(member=member)

                # Create glider if glider information was provided
                glider_created = False
                glider = None
                if all(
                    form.cleaned_data.get(field)
                    for field in ["glider_n_number", "glider_make", "glider_model"]
                ):
                    from logsheet.models import Glider

                    try:
                        # N-number is already normalized to uppercase in form validation
                        glider = Glider.objects.create(
                            n_number=form.cleaned_data["glider_n_number"],
                            make=form.cleaned_data["glider_make"],
                            model=form.cleaned_data["glider_model"],
                            club_owned=False,
                            is_active=True,
                            seats=1,  # Default to single-seat, can be updated later
                        )
                        # Link the glider to the visiting pilot as owner
                        glider.owners.add(member)
                        glider_created = True
                        logger.info(
                            f"Created glider {glider.n_number} for visiting pilot {member.email}"
                        )
                    except IntegrityError:
                        logger.warning(
                            f"IntegrityError: Duplicate N-number when creating glider for visiting pilot {member.email} (N-number: {form.cleaned_data['glider_n_number']})"
                        )
                        messages.warning(
                            request,
                            "A glider with this N-number already exists in the system. Your account was created, but the glider was not added.",
                        )
                        # Don't fail the whole registration if glider creation fails
                        # The member account is still created successfully
                    except Exception as e:
                        # Catch any unexpected exceptions during glider creation (e.g., database errors, other runtime exceptions)
                        # We use a broad exception handler here because glider registration is optional and should not
                        # prevent member account creation. IntegrityError is handled separately above.
                        logger.error(
                            f"Error creating glider for visiting pilot {member.email}: {type(e).__name__}: {e}",
                            exc_info=True,
                        )
                        messages.warning(
                            request,
                            "An error occurred while adding your glider. Your account was created, but the glider was not added.",
                        )
                        # Don't fail the whole registration if glider creation fails
                        # The member account is still created successfully

                logger.info(
                    f"Visiting pilot registered: {member.email} ({member.first_name} {member.last_name})"
                    + (
                        f" with glider {glider.n_number}"
                        if glider_created and glider
                        else ""
                    )
                )

                # Show success message with different content based on auto-approval
                glider_msg = (
                    f"Your glider ({glider.n_number}) has been added to the system. "
                    if glider_created and glider
                    else ""
                )
                if config.visiting_pilot_auto_approve:
                    messages.success(
                        request,
                        f"Welcome {member.first_name}! Your account has been created and activated. {glider_msg}"
                        f"You can now be added to flight logs. Please check in with the duty officer.",
                    )
                else:
                    messages.success(
                        request,
                        f"Thank you {member.first_name}! Your registration has been submitted for approval. {glider_msg}"
                        f"Please check in with the duty officer who will activate your account.",
                    )

                return render(
                    request,
                    "members/visiting_pilot_success.html",
                    {
                        "member": member,
                        "config": config,
                        "auto_approved": config.visiting_pilot_auto_approve,
                        "glider": glider if glider_created else None,
                    },
                )

            except Exception as e:
                logger.error(f"Error creating visiting pilot account: {e}")
                messages.error(
                    request,
                    "An error occurred while creating your account. Please contact the duty officer for assistance.",
                )
                return render(
                    request,
                    "members/visiting_pilot_signup.html",
                    {"form": form, "config": config},
                )
    else:
        form = VisitingPilotSignupForm()

    return render(
        request, "members/visiting_pilot_signup.html", {"form": form, "config": config}
    )


@login_required
@user_passes_test(_visiting_pilot_manager)
@require_http_methods(["GET"])
def visiting_pilot_qr_code(request):
    """
    Generate QR code for visiting pilot signup.
    Only accessible to logged-in users (duty officers, etc.)
    """
    try:
        from io import BytesIO

        import qrcode
        from qrcode.constants import ERROR_CORRECT_L

        # Get the site configuration and generate daily token
        config = SiteConfiguration.objects.first()
        if not config:
            logger.warning(
                "SiteConfiguration row is missing. Cannot generate visiting pilot QR code."
            )
            raise Http404("Visiting pilot signup not configured")
        if not config.visiting_pilot_enabled:
            raise Http404("Visiting pilot signup not configured")

        # Get or create today's token
        token = config.get_or_create_daily_token()

        # Build the full URL for the signup page with token
        # Reuse config.canonical_url to avoid redundant DB query
        canonical_base = config.canonical_url if config.canonical_url else None
        signup_url = build_absolute_url(
            reverse("members:visiting_pilot_landing", args=[token]),
            canonical=canonical_base,
        )

        # Generate QR code
        qr = qrcode.QRCode(
            version=1,
            error_correction=ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(signup_url)
        qr.make(fit=True)

        # Create image
        img = qr.make_image(fill_color="black", back_color="white")

        # Save to BytesIO
        buffer = BytesIO()
        img.save(buffer, "PNG")
        buffer.seek(0)

        response = HttpResponse(buffer.getvalue(), content_type="image/png")
        response["Content-Disposition"] = 'inline; filename="visiting_pilot_qr.png"'
        return response

    except ImportError:
        # qrcode not installed
        messages.error(
            request,
            "QR code generation is not available. Please install the qrcode package.",
        )
        return redirect("home")
    except Exception as e:
        logger.error(f"Error generating QR code: {e}")
        messages.error(request, "An error occurred generating the QR code.")
        return redirect("home")


@login_required
@user_passes_test(_visiting_pilot_manager)
def visiting_pilot_qr_display(request):
    """
    Display page with QR code and instructions for duty officers.
    """
    config = SiteConfiguration.objects.first()
    if not config:
        logger.warning(
            "SiteConfiguration row is missing. Visiting pilot QR display is unavailable."
        )
        messages.warning(request, "Visiting pilot signup is currently disabled.")
        return redirect("home")
    if not config.visiting_pilot_enabled:
        messages.warning(request, "Visiting pilot signup is currently disabled.")
        return redirect("home")

    # Get or create today's token
    token = config.get_or_create_daily_token()

    qr_url = reverse("members:visiting_pilot_qr_code")
    # Reuse config.canonical_url to avoid redundant DB query
    canonical_base = config.canonical_url if config.canonical_url else None
    signup_url = build_absolute_url(
        reverse("members:visiting_pilot_landing", args=[token]),
        canonical=canonical_base,
    )

    return render(
        request,
        "members/visiting_pilot_qr_display.html",
        {"config": config, "qr_url": qr_url, "signup_url": signup_url},
    )


#########################
# Safety Report Views
#########################


@active_member_required
def safety_report_submit(request):
    """
    Allow any active member to submit a safety report/suggestion.

    If the report is anonymous, we do NOT record the reporter's identity -
    truly honoring the anonymity request per Issue #554 guidance.
    """
    config = SiteConfiguration.objects.first()

    if request.method == "POST":
        form = SafetyReportForm(request.POST)
        if form.is_valid():
            report = form.save(commit=False)

            # Only record reporter if NOT anonymous
            if not report.is_anonymous:
                report.reporter = request.user

            report.save()

            # Send email notification to safety officers
            _notify_safety_officers_of_new_report(report)

            messages.success(
                request,
                "Thank you for your safety report. Our safety team will review it.",
            )
            return redirect("home")
    else:
        form = SafetyReportForm()

    return render(
        request,
        "members/safety_report_form.html",
        {"form": form, "config": config},
    )


def _notify_safety_officers_of_new_report(report):
    """
    Send email and in-app notifications to all safety officers about a new report.
    """
    from django.template.loader import render_to_string

    from utils.email import send_mail

    try:
        # Get all safety officers
        safety_officers = Member.objects.filter(safety_officer=True, is_active=True)

        if not safety_officers.exists():
            logger.warning(
                "No safety officers configured to receive safety report notifications"
            )
            return

        config = SiteConfiguration.objects.first()

        # Build context for email — reuse already-fetched config to avoid a
        # second SiteConfiguration DB query inside get_canonical_url().
        if config and getattr(config, "canonical_url", None):
            site_url = config.canonical_url
        else:
            site_url = get_canonical_url()
        report_path = None
        try:
            report_path = reverse("members:safety_report_detail", args=[report.pk])
        except NoReverseMatch:
            logger.debug(
                "Could not reverse members:safety_report_detail for report %s",
                report.pk,
            )
        report_url = (
            build_absolute_url(report_path, canonical=site_url) if report_path else None
        )

        context = {
            "report": report,
            "club_name": config.club_name if config else "Club",
            "site_url": site_url,
            "report_url": report_url,
            "reporter_display": report.get_reporter_display(),
        }

        # Render templates
        subject = (
            f"[{config.club_name if config else 'Club'}] New Safety Report Submitted"
        )
        html_message = render_to_string(
            "members/emails/safety_report_notification.html", context
        )
        text_message = render_to_string(
            "members/emails/safety_report_notification.txt", context
        )

        # Get recipient emails
        recipient_emails = [
            officer.email for officer in safety_officers if officer.email
        ]

        if recipient_emails:
            send_mail(
                subject=subject,
                message=text_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=recipient_emails,
                html_message=html_message,
                fail_silently=False,
            )

        # Create in-app notifications
        if Notification is not None:
            notification_message = (
                f"New safety report submitted: {report.get_reporter_display()}"
            )
            # Reuse the path already resolved above — keeps email and
            # in-app notification URLs in sync with a single reverse() call.
            detail_url = report_path

            for officer in safety_officers:
                try:
                    Notification.objects.create(
                        user=officer,
                        message=notification_message,
                        url=detail_url,
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to create notification for safety officer {officer}: {e}"
                    )

    except Exception as e:
        logger.error(f"Failed to send safety report notifications: {e}")


#########################
# Custom Password Reset View
#########################


class CustomPasswordResetView(auth_views.PasswordResetView):
    """
    Custom password reset view that injects canonical URL into email context.

    This ensures password reset emails use the canonical URL from SiteConfiguration
    database field instead of relying on request.get_host() which can vary.

    Issue #612: Fixes password manager domain mismatch between login and email URLs.
    """

    form_class = DirectRecipientPasswordResetForm

    def form_valid(self, form):
        """Override to inject canonical URL before sending email."""
        # Get canonical URL and parse it
        canonical_url = get_canonical_url()
        if canonical_url:
            from urllib.parse import urlparse

            parsed = urlparse(canonical_url)
            # Set extra_email_context with canonical domain/protocol
            # These will override Django's default protocol/domain in the email template
            email_context = dict(self.extra_email_context or {})
            email_context.update(
                {
                    "protocol": parsed.scheme,
                    "domain": parsed.netloc,
                }
            )
            self.extra_email_context = email_context

        return super().form_valid(form)


class CustomPasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    """Avoid saving stale member fields when a reset races another update."""

    form_class = PasswordResetConfirmForm
