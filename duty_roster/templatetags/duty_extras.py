"""Template tags and filters for the duty calendar templates.

``get_roster_message`` returns ``DutyRosterMessage.get_message()``, which is
``None`` unless there is an active message with content, and
``contact_field_is_shared`` reads the ``shared`` entry returned by
``members.utils.permissions.contact_field_visibility``. ``dict_get`` is also
defined, identically, in ``roster_extras``.
"""

from django import template

from duty_roster.models import DutyRosterMessage
from members.utils.permissions import contact_field_visibility

register = template.Library()


@register.filter
def dict_get(d, key):
    return d.get(key)


@register.simple_tag
def contact_field_is_shared(member, field, site_config=None):
    return contact_field_visibility(member, field, site_config)["shared"]


@register.simple_tag
def get_roster_message():
    """
    Get the current active roster message (Issue #551).

    Returns:
        DutyRosterMessage instance or None if no active message exists.

    Usage in templates:
        {% load duty_extras %}
        {% get_roster_message as roster_message %}
        {% if roster_message %}
            {{ roster_message.content|safe }}
        {% endif %}
    """
    return DutyRosterMessage.get_message()
