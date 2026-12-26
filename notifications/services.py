"""The member-facing notification display policy, shared by both displays.

``get_display_notifications`` is what the page-top block
(``context_processors.notifications``) and the notifications page
(``views.notifications_list``) both show, so the two display the same set.
"""

from .models import Notification


def get_display_notifications(user):
    """Return the notifications to show ``user``, newest first, as a list.

    Starts from ``Notification.objects.for_display(user)`` and leaves out
    overdue-SPR reminders when
    ``instructors.utils.get_instructor_has_overdue_sprs(user)`` is false.
    Such a reminder is recognised from its message text by
    ``instructors.utils.is_overdue_spr_notification_message``. No row is
    changed or deleted; a reminder that is left out is only not displayed.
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
    # The overdue check costs a query, so it runs only when a reminder is
    # present to be filtered.
    if not spr_reminders or get_instructor_has_overdue_sprs(user):
        return notifications
    return [n for n in notifications if n not in spr_reminders]
