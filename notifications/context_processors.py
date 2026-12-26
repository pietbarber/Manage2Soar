"""Template context processor that supplies the member's notifications.

``notifications`` is appended to the template context processors in
``manage2soar/settings.py``. For an authenticated user it adds
``Notification.objects.for_display(user)`` to the context as
``notifications``; for anyone else it adds an empty list.

One rule is applied here and not in ``for_display``: an overdue-SPR
reminder (recognised from its message text by
``instructors.utils.is_overdue_spr_notification_message``) is left out when
``instructors.utils.get_instructor_has_overdue_sprs`` is false for the
requesting user. The notification row itself is not changed. The
notifications list page passes its own ``notifications`` value, so this
rule does not apply there.
"""

from .models import Notification


def _is_stale_overdue_spr_notification(notification, has_overdue_sprs):
    from instructors.utils import is_overdue_spr_notification_message

    if not is_overdue_spr_notification_message(notification.message):
        return False

    return not has_overdue_sprs


def notifications(request):
    if request.user.is_authenticated:
        from instructors.utils import (
            get_instructor_has_overdue_sprs,
            is_overdue_spr_notification_message,
        )

        notifications_qs = Notification.objects.for_display(request.user)

        notifications = list(notifications_qs)
        if notifications:
            has_overdue_spr_notifications = any(
                is_overdue_spr_notification_message(notification.message)
                for notification in notifications
            )
            has_overdue_sprs = (
                get_instructor_has_overdue_sprs(request.user)
                if has_overdue_spr_notifications
                else False
            )

            notifications = [
                notification
                for notification in notifications
                if not _is_stale_overdue_spr_notification(
                    notification,
                    has_overdue_sprs,
                )
            ]
    else:
        notifications = []
    return {"notifications": notifications}
