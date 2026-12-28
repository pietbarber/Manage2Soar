"""Logsheet action policies. Views retain membership and scope checks."""

from members.authorization import resolve_authorization

FINANCE_PERMISSION = "logsheet.can_manage_logsheet_finances"
FINANCE_EXPORT_PERMISSION = "logsheet.can_export_logsheet_finances"
STATS_DUMP_EXPORT_PERMISSION = "logsheet.can_export_stats_dump"
UNFINALIZE_PERMISSION = "logsheet.can_unfinalize_logsheet"
MAINTENANCE_PERMISSION = "logsheet.can_manage_maintenance_deadlines"
OIL_CHANGE_PERMISSION = "logsheet.can_manage_oil_changes"
COMMERCIAL_TICKET_PERMISSION = "logsheet.can_issue_commercial_tickets"
TOW_LOGBOOK_PERMISSION = "logsheet.can_view_tow_logbook"


def has_logsheet_finance_access(user, *, export=False):
    """Check the registered finance capability."""
    permission = FINANCE_EXPORT_PERMISSION if export else FINANCE_PERMISSION
    return resolve_authorization(user, permission).allow


def has_stats_dump_export_access(user):
    """Check the registered stats capability."""
    return resolve_authorization(user, STATS_DUMP_EXPORT_PERMISSION).allow


def has_maintenance_access(user):
    return resolve_authorization(user, MAINTENANCE_PERMISSION).allow


def has_oil_change_access(user):
    return resolve_authorization(user, OIL_CHANGE_PERMISSION).allow


def has_commercial_ticket_access(user):
    return bool(
        resolve_authorization(user, COMMERCIAL_TICKET_PERMISSION).allow
        or has_logsheet_finance_access(user)
    )


def can_view_tow_logbook(user):
    if not resolve_authorization(user, TOW_LOGBOOK_PERMISSION).allow:
        return False
    if not user.is_superuser:
        return True
    # The personal logbook historically required tow eligibility even for
    # administrators. Django's superuser shortcut alone cannot establish it.
    from django.contrib.auth.models import Permission
    from django.db.models import Q

    return Permission.objects.filter(
        Q(user=user) | Q(group__user=user),
        content_type__app_label="logsheet",
        content_type__model="logsheet",
        codename="can_view_tow_logbook",
    ).exists()


def can_unfinalize_logsheet(user, logsheet):
    """Allow explicit grants or the latest finalizer."""
    decision = resolve_authorization(user, UNFINALIZE_PERMISSION)
    if decision.allow or decision.reason != "no_grant":
        return decision.allow
    from logsheet.models import RevisionLog

    finalizer_id = (
        RevisionLog.objects.filter(logsheet=logsheet, note="Logsheet finalized")
        .order_by("-revised_at", "-pk")
        .values_list("revised_by_id", flat=True)
        .first()
    )
    return finalizer_id is not None and finalizer_id == user.pk


def can_edit_logsheet(user, logsheet):
    """Open sheets require an active account. Views enforce membership."""
    if logsheet.finalized:
        return can_unfinalize_logsheet(user, logsheet)
    return bool(
        getattr(user, "is_authenticated", False) and getattr(user, "is_active", False)
    )
