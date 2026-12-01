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
