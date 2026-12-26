"""Template filters and tags for member names, phone numbers and role badges.

``password_reset_lifetime`` gives the reset-link lifetime for the password
reset pages and e-mails.

The roles shown by ``render_duties`` come from ``get_member_role_metadata`` in
``members.utils.roles``. ``member_roles`` and the legend markup in
``duty_badge_legend`` carry their own hard-coded role lists, which have to be
edited by hand when a role is added.

``duty_badge_legend`` caches the role titles it reads from
``SiteConfiguration`` for an hour under its own cache key and lets the entry
expire, so a changed title can take up to an hour to show in the legend.
``duty_emoji_legend`` is an alias kept for existing templates.
"""

# ya know, sometimes, I don't want to construct a person's name from all these fields.
# This is a small template filter that will display a member's name in a more human-readable format.
# I wish people would be simple with a first name and a last name. Why do they have to be all difficult
# with name suffixes, and middle initials, and nicknames? 😂


import math
import re

from django import template
from django.conf import settings
from django.utils.html import escape, format_html_join
from django.utils.safestring import mark_safe

from members.utils.kiosk import is_kiosk_session as check_kiosk_session
from members.utils.roles import get_member_role_metadata
from siteconfig.models import SiteConfiguration, get_member_profile_field_policy

register = template.Library()


@register.simple_tag
def password_reset_lifetime():
    """How long a password-reset link stays valid, in words.

    Read from ``PASSWORD_RESET_TIMEOUT``, the setting Django enforces, so the
    wording on the reset pages and e-mails follows the setting. Whole days
    are given in days from two days up ("3 days"); anything else is rounded
    up to whole hours ("24 hours", "1 hour"), so a setting that is not a
    whole number of hours is stated as up to an hour longer than it is.
    """
    seconds = settings.PASSWORD_RESET_TIMEOUT
    days, remainder = divmod(seconds, 86400)
    if days >= 2 and remainder == 0:
        return f"{days} days"
    hours = max(1, math.ceil(seconds / 3600))
    return "1 hour" if hours == 1 else f"{hours} hours"


@register.filter
def full_display_name(member):
    """Returns the member's full display name with nickname, middle initial, suffix, etc."""
    if not member:
        return ""

    parts = []
    if member.first_name:
        parts.append(member.first_name)

    if member.middle_initial:
        parts.append(member.middle_initial)

    if member.nickname:
        parts.append(f"“{member.nickname}”")

    if member.last_name:
        parts.append(member.last_name)

    if member.name_suffix:
        parts.append(member.name_suffix)

    return " ".join(parts)


@register.filter
def format_us_phone(value):
    """Format a 10-digit US phone number into +1-AAA-BBB-CCCC"""
    digits = phone_digits(value)
    if len(digits) == 10:
        return f"+1 {digits[0:3]}-{digits[3:6]}-{digits[6:]}"
    return value  # Fallback: return original


@register.filter
def phone_digits(value):
    """Strip everything but digits from a phone value, for comparisons."""
    return re.sub(r"\D", "", str(value or ""))


@register.filter
def phones_equivalent(phone_a, phone_b):
    """True when two phone values are the same number (directory dedup).

    Compares digit-only forms, but only for values that contain no letters:
    vanity formats such as ``800-FLOWERS`` and ``800-GOFEDEX`` share the
    digit prefix ``800`` yet are distinct numbers, so a value containing any
    letter is never treated as equivalent to another number.
    """
    if not phone_a or not phone_b:
        return False
    str_a = str(phone_a)
    str_b = str(phone_b)
    if any(char.isalpha() for char in str_a) or any(char.isalpha() for char in str_b):
        return False
    digits_a = phone_digits(str_a)
    return bool(digits_a) and digits_a == phone_digits(str_b)


@register.filter
def preferred_phone(obj):
    """Return the phone number to display when only one may be shown.

    Mobile is the club's preferred contact number (issue #1174); fall back
    to the home/landline number. Works on any object exposing the same
    attribute names (Member, MembershipApplication, ...).
    """
    return getattr(obj, "mobile_phone", None) or getattr(obj, "phone", None) or ""


@register.filter
def render_duties(member):
    duties = []
    for role in get_member_role_metadata():
        if not role["show_in_duties"]:
            continue
        if getattr(member, role["field"], False):
            duties.append(
                (
                    role["badge_class"],
                    role["label"],
                    role["icon"],
                    role["label"],
                )
            )

    if duties:
        return format_html_join(
            "",
            '<span class="badge {} me-1" title="{}"><i class="bi {}"></i> {}</span>',
            duties,
        )

    return mark_safe('<span class="text-muted fst-italic">None assigned</span>')


@register.filter
def pluck_ids(members):
    """Extract member IDs from a collection of members"""
    # Check if it's a single Django model instance
    if hasattr(members, "_meta"):  # _meta is specific to Django model instances
        return [str(members.pk)]
    # Check if it's an iterable collection but not a string
    elif hasattr(members, "__iter__") and not isinstance(members, str):
        try:
            return [str(member.pk) for member in members]
        except TypeError:
            return []
    return []


@register.filter
def member_roles(member):
    """Extract role information from a single member for search/filtering"""
    roles = []
    if member.instructor:
        roles.append("instructor")
    if member.towpilot:
        roles.append("towpilot")
    if member.duty_officer:
        roles.append("duty_officer")
    if member.assistant_duty_officer:
        roles.append("assistant_duty_officer")
    if member.director:
        roles.append("director")
    if member.member_manager:
        roles.append("member_manager")
    if member.webmaster:
        roles.append("webmaster")
    if member.treasurer:
        roles.append("treasurer")
    if member.secretary:
        roles.append("secretary")
    return " ".join(roles)


# Plain-text role-title fields rendered by duty_badge_legend(), cached as a
# values() dict under _DUTY_BADGE_CACHE_KEY. Caching the dict instead of the
# SiteConfiguration model keeps credential material (e.g. the encrypted
# Turnstile secret, issue #1099) out of the cache backend entirely --
# serialize=False on a field does not stop model pickling by cache backends.
_DUTY_BADGE_CACHE_KEY = "site_configuration_role_titles"
_DUTY_BADGE_TITLE_FIELDS = (
    "instructor_title",
    "towpilot_title",
    "duty_officer_title",
    "assistant_duty_officer_title",
    "secretary_title",
    "treasurer_title",
)


@register.simple_tag
def duty_badge_legend():
    # Cache only the role titles this tag renders, or use defaults if no
    # SiteConfiguration row exists
    from django.core.cache import cache

    titles = cache.get(_DUTY_BADGE_CACHE_KEY)
    if titles is None:
        titles = SiteConfiguration.objects.values(*_DUTY_BADGE_TITLE_FIELDS).first()
        # Cache for 1 hour since site configuration rarely changes. A missing
        # row is not cached, so it is re-checked on the next call.
        if titles is not None:
            cache.set(_DUTY_BADGE_CACHE_KEY, titles, 3600)
    # Escape dynamic content to prevent XSS
    instructor = escape(titles["instructor_title"] if titles else "Instructor")
    towpilot = escape(titles["towpilot_title"] if titles else "Tow Pilot")
    duty_officer = escape(titles["duty_officer_title"] if titles else "Duty Officer")
    assistant_duty_officer = escape(
        titles["assistant_duty_officer_title"] if titles else "Assistant Duty Officer"
    )
    secretary = escape(titles["secretary_title"] if titles else "Secretary")
    treasurer = escape(titles["treasurer_title"] if titles else "Treasurer")
    # Dynamic content is properly escaped above - safe to use mark_safe
    return mark_safe(
        f"""
        <div class='accordion mb-4' id='badgeLegendAccordion'>
            <div class='accordion-item'>
                <h2 class='accordion-header' id='headingLegend'>
                    <button class='accordion-button collapsed' type='button' data-bs-toggle='collapse' data-bs-target='#collapseLegend' aria-expanded='false' aria-controls='collapseLegend'>
                        <i class="bi bi-info-circle me-2"></i> Role Badge Legend
                    </button>
                </h2>
                <div id='collapseLegend' class='accordion-collapse collapse' aria-labelledby='headingLegend' data-bs-parent='#badgeLegendAccordion'>
                    <div class='accordion-body'>
                        <div class='row g-3'>
                            <div class='col-md-6'>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-primary me-3'><i class='bi bi-mortarboard'></i> {instructor}</span>
                                    <small class='text-muted'>Flight training</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-success me-3'><i class='bi bi-airplane'></i> {towpilot}</span>
                                    <small class='text-muted'>Aircraft operations</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-warning text-dark me-3'><i class='bi bi-clipboard-check'></i> {duty_officer}</span>
                                    <small class='text-muted'>Daily operations</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-info me-3'><i class='bi bi-person-check'></i> {assistant_duty_officer}</span>
                                    <small class='text-muted'>Assistant operations</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-secondary me-3'><i class='bi bi-pen'></i> {secretary}</span>
                                    <small class='text-muted'>Club administration</small>
                                </div>
                            </div>
                            <div class='col-md-6'>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-success me-3'><i class='bi bi-cash-coin'></i> {treasurer}</span>
                                    <small class='text-muted'>Financial management</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-dark me-3'><i class='bi bi-globe'></i> Webmaster</span>
                                    <small class='text-muted'>Website management</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-danger me-3'><i class='bi bi-person-badge'></i> Director</span>
                                    <small class='text-muted'>Board member</small>
                                </div>
                                <div class='d-flex align-items-center mb-2'>
                                    <span class='badge bg-purple me-3'><i class='bi bi-person-rolodex'></i> Member Manager</span>
                                    <small class='text-muted'>Membership management</small>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>
        """
    )


# Keep the old function name for backward compatibility
@register.simple_tag
def duty_emoji_legend():
    """
    DEPRECATED: This is a backward compatibility wrapper for legacy templates.
    Please migrate to `duty_badge_legend` in future template updates.
    """
    return duty_badge_legend()


@register.simple_tag(takes_context=True)
def can_view_personal_info_tag(context, member):
    """Template tag wrapper for members.utils.can_view_personal_info.

    Usage: {% if can_view_personal_info_tag member %} ... {% endif %}
    """
    from members.utils import can_view_personal_info

    request = context.get("request")
    user = getattr(request, "user", None) if request else None
    return can_view_personal_info(user, member)


@register.simple_tag
def can_self_edit_profile_field(field, site_config=None):
    """Return whether the club permits direct member self-service for a field."""
    return get_member_profile_field_policy(field, site_config) == "direct"


@register.simple_tag(takes_context=True)
def is_kiosk_session(context):
    """
    Check if the current session is a kiosk session (Issue #364).

    Returns True if the user was authenticated via kiosk token by the
    KioskAutoLoginMiddleware, which means we should hide the logout button
    and treat them specially.

    Uses shared utility function from members.utils.kiosk.

    Usage: {% is_kiosk_session as kiosk_mode %}
           {% if not kiosk_mode %}...logout button...{% endif %}
    """
    request = context.get("request")
    if not request:
        return False

    return check_kiosk_session(request)
