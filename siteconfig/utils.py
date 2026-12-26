"""Lookups for the club's name-ordering preference and role titles.

``get_member_name_ordering`` returns the ``order_by`` field tuple for
member name lists. ``get_role_title`` returns the club's wording for a
duty or officer role key: the title stored on ``SiteConfiguration`` for
the built-in keys (a built-in default when no configuration row exists),
otherwise, when dynamic duty roles are enabled, the title for an active
``duty_roster.DutyRoleDefinition`` (the configured title of its legacy key
if it has one, else its display name), otherwise the key converted to
title case. Both functions query ``SiteConfiguration`` on each call unless
``get_member_name_ordering`` is handed the instance.
"""

from siteconfig.models import MemberNameOrdering, SiteConfiguration


def get_member_name_ordering(site_config=None):
    """Return the ordering tuple for member/pilot name dropdowns.

    Honors the club's configured preference while always using the other
    name field as a tie-breaker.
    """
    if site_config is None:
        site_config = SiteConfiguration.objects.first()
    primary = (
        site_config.member_name_ordering
        if site_config and hasattr(site_config, "member_name_ordering")
        else MemberNameOrdering.LAST_NAME
    )
    if primary == MemberNameOrdering.LAST_NAME:
        return ("last_name", "first_name")
    return ("first_name", "last_name")


def get_role_title(role):
    config = SiteConfiguration.objects.first()
    default_titles = {
        "duty_officer": "Duty Officer",
        "assistant_duty_officer": "Assistant Duty Officer",
        "towpilot": "Tow Pilot",
        "instructor": "Instructor",
        "commercial_pilot": "Commercial Pilot",
        "secretary": "Secretary",
        "treasurer": "Treasurer",
        "surge_towpilot": "Surge Tow Pilot",
        "surge_instructor": "Surge Instructor",
    }

    if not config:
        # Fallbacks
        return default_titles.get(role, role.replace("_", " ").title())

    mapping = {
        "duty_officer": config.duty_officer_title,
        "assistant_duty_officer": config.assistant_duty_officer_title,
        "towpilot": config.towpilot_title,
        "instructor": config.instructor_title,
        "commercial_pilot": config.commercial_pilot_title,
        "secretary": config.secretary_title,
        "treasurer": config.treasurer_title,
        "surge_towpilot": config.surge_towpilot_title or "Surge Tow Pilot",
        "surge_instructor": config.surge_instructor_title or "Surge Instructor",
    }

    # Legacy terminology in Site Configuration always wins for legacy keys.
    if role in mapping:
        return mapping[role]

    # For dynamic roles, resolve display name from role registry when enabled.
    if config.enable_dynamic_duty_roles:
        from duty_roster.models import DutyRoleDefinition

        role_def = DutyRoleDefinition.objects.filter(
            site_configuration=config,
            key=role,
            is_active=True,
        ).first()
        if role_def:
            # If dynamic role maps to a legacy key, keep terminology precedence.
            if role_def.legacy_role_key and role_def.legacy_role_key in mapping:
                return mapping[role_def.legacy_role_key]
            return role_def.display_name

    return mapping.get(role, role.replace("_", " ").title())
