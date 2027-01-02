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
    SPR reminders that no longer apply:

    - the instructor's consolidated SPR notice, recognised as the row their
      ``instructors.models.SPRReminderState`` links, when
      ``instructors.utils.get_instructor_has_outstanding_sprs(user)`` is
      false;
    - overdue-SPR reminders written before that notice existed, recognised
      from their message text by
      ``instructors.utils.is_overdue_spr_notification_message``, when
      ``instructors.utils.get_instructor_has_overdue_sprs(user)`` is false.

    No row is changed or deleted; a reminder that is left out is only not
    displayed.

    The lookup of the notice and both checks run in one ``atomic`` block of
    their own. When any of them raises, for instance because the stored
    ``SiteConfiguration.club_timezone`` is not a time zone, the error is
    logged and the whole ``for_display`` set is returned, reminders
    included, so the page still renders; a database error there leaves a
    caller's transaction usable.
    """
    # Imported at call time, as the context processor did before this helper
    # existed, so importing ``notifications`` does not load ``instructors``.
    from instructors.models import SPRReminderState
    from instructors.utils import (
        get_instructor_has_outstanding_sprs,
        get_instructor_has_overdue_sprs,
        is_overdue_spr_notification_message,
    )

    notifications = list(Notification.objects.for_display(user))
    if not notifications:
        return notifications

    text_reminders = {
        n.pk for n in notifications if is_overdue_spr_notification_message(n.message)
    }
    hidden = set()
    try:
        # In a savepoint: a database error swallowed below must not poison a
        # transaction the caller has open.
        with transaction.atomic():
            # One query for a member who has anything to display; the checks
            # below cost more (the club's time zone and the flights) and run
            # only when a reminder is present to be filtered.
            notice_id = (
                SPRReminderState.objects.filter(
                    instructor=user, notice_id__in=[n.pk for n in notifications]
                )
                .values_list("notice_id", flat=True)
                .first()
            )
            earlier_reminders = text_reminders - {notice_id}
            if notice_id is not None and not get_instructor_has_outstanding_sprs(user):
                hidden.add(notice_id)
            if earlier_reminders and not get_instructor_has_overdue_sprs(user):
                hidden |= earlier_reminders
    except Exception:
        # This runs on every page of a member with a notification. Showing a
        # reminder that may be stale is better than failing all of them.
        logger.exception(
            "SPR reminder check failed for user %s; showing their "
            "notifications unfiltered",
            user.pk,
        )
        return notifications
    return [n for n in notifications if n.pk not in hidden]
