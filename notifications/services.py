"""The member-facing notification display policy, shared by both displays.

``get_display_notifications`` is what the page-top block
(``context_processors.notifications``) and the notifications page
(``views.notifications_list``) both show, so the two display the same set.
"""

import logging

from django.db import transaction

from .models import Notification

logger = logging.getLogger(__name__)


def get_display_notifications(user):
    """Return the notifications to show ``user``, newest first, as a list.

    Starts from ``Notification.objects.for_display(user)`` and leaves out
    overdue-SPR reminders when
    ``instructors.utils.get_instructor_has_overdue_sprs(user)`` is false.
    Such a reminder is recognised from its message text by
    ``instructors.utils.is_overdue_spr_notification_message``. No row is
    changed or deleted; a reminder that is left out is only not displayed.

    The check runs in its own ``atomic`` block. When it raises, for instance
    because the stored ``SiteConfiguration.club_timezone`` is not a time
    zone, the error is logged and the whole ``for_display`` set is returned,
    reminders included, so the page still renders; a database error there
    leaves a caller's transaction usable.
    """
    # Imported at call time, as the context processor did before this helper
    # existed, so importing ``notifications`` does not load ``instructors``.
    from instructors.utils import (
        get_instructor_has_overdue_sprs,
        is_overdue_spr_notification_message,
    )

    notifications = list(Notification.objects.for_display(user))
    spr_reminders = [
        notification
        for notification in notifications
        if is_overdue_spr_notification_message(notification.message)
    ]
    # The overdue check costs two queries (the club's time zone and the
    # flights), so it runs only when a reminder is present to be filtered.
    if not spr_reminders:
        return notifications
    try:
        # In a savepoint: a database error swallowed below must not poison a
        # transaction the caller has open.
        with transaction.atomic():
            has_overdue = get_instructor_has_overdue_sprs(user)
    except Exception:
        # This runs on every page of a member with a reminder. Showing a
        # reminder that may be stale is better than failing all of them.
        logger.exception(
            "Overdue SPR check failed for user %s; showing their "
            "notifications unfiltered",
            user.pk,
        )
        return notifications
    if has_overdue:
        return notifications
    return [n for n in notifications if n not in spr_reminders]
