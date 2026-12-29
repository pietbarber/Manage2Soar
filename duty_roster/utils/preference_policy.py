"""Shared rules for the role percentages on a ``DutyPreference``.

``DutyPreferenceForm`` and the ``backfill_duty_preferences`` command both use
this module, so a row the command creates is one the member's own form
accepts. The rules:

- A percentage is accepted only for a role the member holds
  (``utils.roles.member_has_role``) and the club schedules
  (``scheduled_preference_roles``); every other percentage is zero.
- A member with exactly one accepted role has it at 100.
  ``DutyPreferenceForm.clean`` applies this to the posted values, and
  ``even_split_role_percentages`` produces it for the backfill.
- The percentages total either 0 or 99-100 (``percent_total_is_valid``).

``even_split_role_percentages`` is the default the backfill uses when a member
has stated no preference. It is a policy choice kept in one place so it can be
changed without touching the validation rules.
"""

from duty_roster.models import DutyRoleDefinition

from .roles import member_has_role

# Member role attribute -> DutyPreference percentage field, in display order.
DUTY_ROLE_FIELDS = [
    ("instructor", "instructor_percent"),
    ("duty_officer", "duty_officer_percent"),
    ("assistant_duty_officer", "ado_percent"),
    ("towpilot", "towpilot_percent"),
    ("commercial_pilot", "commercial_pilot_percent"),
]

# 99 is allowed so that thirds (33 + 33 + 33, or 33 + 66) are a valid split.
MIN_VALID_PERCENT_TOTAL = 99
MAX_VALID_PERCENT_TOTAL = 100

# SiteConfiguration flag that says whether the club schedules each role.
_SCHEDULE_FLAGS = {
    "instructor": "schedule_instructors",
    "duty_officer": "schedule_duty_officers",
    "assistant_duty_officer": "schedule_assistant_duty_officers",
    "towpilot": "schedule_tow_pilots",
    "commercial_pilot": "schedule_commercial_pilots",
}


def scheduled_preference_roles(site_config) -> set[str]:
    """Return the role attributes whose percentage the club's members may set.

    Without a site configuration every role counts. With dynamic duty roles
    enabled and at least one active ``DutyRoleDefinition``, a role counts when
    an active definition names it as its ``legacy_role_key``; the
    ``schedule_*`` flags are not consulted then. Otherwise the ``schedule_*``
    flags decide. A dynamic role with no ``legacy_role_key`` has no percentage
    field and so never appears here.
    """
    all_roles = {role_attr for role_attr, _field_name in DUTY_ROLE_FIELDS}
    if site_config is None:
        return all_roles

    if site_config.enable_dynamic_duty_roles:
        mapped_legacy_keys = list(
            DutyRoleDefinition.objects.filter(
                site_configuration=site_config, is_active=True
            ).values_list("legacy_role_key", flat=True)
        )
        if mapped_legacy_keys:
            return all_roles.intersection(key for key in mapped_legacy_keys if key)

    return {
        role_attr
        for role_attr, flag_name in _SCHEDULE_FLAGS.items()
        if getattr(site_config, flag_name)
    }


def accepted_percent_fields(member, scheduled_roles=None) -> list[str]:
    """Return the percentage fields ``member`` may set, in display order.

    ``scheduled_roles`` is a collection of role attributes, or ``None`` to
    treat every role as scheduled. No member means no accepted field.
    """
    if not member:
        return []
    return [
        field_name
        for role_attr, field_name in DUTY_ROLE_FIELDS
        if (scheduled_roles is None or role_attr in scheduled_roles)
        and member_has_role(member, role_attr)
    ]


def percent_total_is_valid(total: int) -> bool:
    """Whether a sum of role percentages is all zero or a full split."""
    return total == 0 or MIN_VALID_PERCENT_TOTAL <= total <= MAX_VALID_PERCENT_TOTAL


def even_split_role_percentages(member, scheduled_roles=None) -> dict[str, int]:
    """Return an equal split over the percentage fields ``member`` may set.

    Every percentage field is in the result; fields the member may not set are
    zero. No accepted field gives all zeros and one gives 100. Several each get
    ``100 // n``: 50, 33, 25 or 20. The remainder is not handed to any one
    role, so three roles total 99, which the form accepts as rounding. Each of
    these values has to be in ``percent_options`` in ``views.blackout_manage``,
    or the preference page shows the role at 0 and a save from it zeroes the
    split. With the five fields that exist every such total is valid; a sixth
    field would need a remainder rule here.
    """
    percentages = {field_name: 0 for _role_attr, field_name in DUTY_ROLE_FIELDS}
    accepted = accepted_percent_fields(member, scheduled_roles)
    if accepted:
        share = MAX_VALID_PERCENT_TOTAL // len(accepted)
        for field_name in accepted:
            percentages[field_name] = share
    return percentages
