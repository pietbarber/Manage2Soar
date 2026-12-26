"""Glider queryset used when entering flights.

``get_available_gliders`` leaves out gliders that have an unresolved
grounding issue. It does not filter on ``is_active`` or club ownership.
"""

from django.db.models import Exists, OuterRef

from logsheet.models import Glider, MaintenanceIssue


def get_available_gliders():
    """Include inactive gliders, but exclude unresolved grounding issues in SQL."""
    return Glider.objects.annotate(
        has_unresolved_grounding=Exists(
            MaintenanceIssue.objects.filter(
                glider_id=OuterRef("pk"), grounded=True, resolved=False
            )
        )
    ).filter(has_unresolved_grounding=False)
