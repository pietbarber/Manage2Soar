# Member-Facing Notification Display Policy

Members see only recent notifications. This is a **display** policy: it
controls what is shown, not what is stored.

## 30-day rolling display window (Issue #1168)

- Notifications created more than **30 days** before the current time are hidden
  from both member-facing display paths:
  - the page-top notification block (rendered on every page for authenticated
    members, driven by `notifications.context_processors.notifications`), and
  - the dedicated notifications page (`/notifications/`,
    `notifications.views.notifications_list`).
- The window is rolling and timezone-aware. At request time, the cutoff is
  `django.utils.timezone.now() - timedelta(days=30)`. A notification created
  exactly at the cutoff is still eligible; one older than the cutoff is hidden.
- The filter is applied in the database query —
  `NotificationQuerySet.for_display` in `notifications/models.py` — so both
  display paths share one implementation and cannot drift.
- The window never deletes or mutates records. Expired notifications remain in
  the database with their existing `read` / `dismissed` state. Viewing a page
  changes nothing.
- Dismissal of visible notifications works as before; dismissed notifications
  remain hidden.
- Stale SPR-reminder suppression applies on top of the window in both display
  paths (Issue #1295). Both call
  `notifications.services.get_display_notifications`, which starts from
  `for_display` and leaves out
  - the instructor's consolidated SPR notice (the row linked from their
    `instructors.models.SPRReminderState`) when
    `instructors.utils.get_instructor_has_outstanding_sprs` reports that they
    owe no report, pending or overdue, and
  - overdue-SPR reminders written before that notice existed, recognised by
    their message text, when
    `instructors.utils.get_instructor_has_overdue_sprs` reports that the
    instructor has none overdue.

  Both count from the club's local date. It changes no records either.
  If the lookup of the notice or either check raises, the error is logged
  and the reminders are shown.
- The consolidated SPR notice is one row that is rewritten in place. Each reminder
  that newly falls due (the first time the pending command handles a flight date
  for the instructor, and each weekly overdue run) moves its `created_at` to that
  moment, so the window measures the time since the instructor was last reminded,
  not since the notice was first written. While a report is overdue the weekly
  run keeps the notice inside the window. If no reminder falls due for 30 days,
  for instance because the reminder jobs are not running, the notice is hidden
  like any other notification; if `cleanup_old_notifications` then deletes the
  row, the next run of either reminder command writes a fresh one while the
  instructor still owes a report.

## Display vs. retention

The display window is **not** the retention policy:

| | Display window | Database retention |
|---|---|---|
| Purpose | What members can see | What stays in the database |
| Age | 30 days (rolling, evaluated per request) | 60 days by default (`--days`) |
| Effect | Hides records from member displays | Permanently deletes records (dismissed and undismissed) |
| Where | `notifications/models.py` (`for_display`) | `cleanup_old_notifications` management command (Issue #290) |

The `cleanup_old_notifications` command permanently purges notifications older
than 60 days by default. Whether and when it runs in production is a separate
deployment concern tracked with the Issue #1168 follow-ups (alongside the
corrections to `docs/cronjob-architecture.md`); the display window works
independently of whether any cleanup job is scheduled.
