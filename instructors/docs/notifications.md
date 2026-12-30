# Instructor-related Notifications

This document describes the notifications emitted by the `instructors` app.

## When notifications are created

- InstructionReport created or updated: when an instructor files or edits an instruction report for a student a notification is created for the student. The notification message includes the instructor's display name and the report date. The notification links to the student's instruction record page anchored to the recorded date (for example `/instructors/instruction-record/<member_id>/#flight-2025-10-11`) so the student sees the report within the full site layout.

- GroundInstruction created or updated: when ground instruction is logged a notification is created for the student. The message includes the instructor and date and links to the student's instruction record page anchored to the session date (for example `/instructors/instruction-record/<member_id>/#ground-2025-10-11`).

- MemberQualification created or updated: when a qualification is awarded a notification is created for the member. The message includes the qualification name, awarding instructor (if any) and date. It links to the member's profile when available.

- MemberBadge awarded: when a badge is awarded, a notification is created for the member and links to the badge board.

## Email Notifications (Issue #366)

In addition to in-app notifications, instruction reports trigger email delivery:

## Instructor SPR Reminder Flow (Issue #887)

Instructor SPR reminders now happen in three layers:

- **Immediate in-app reminder on landed flight**: `logsheet.signals.notify_instructor_on_flight_created()` creates a dashboard notification when an instruction flight lands. This remains the fastest in-product cue that a report is needed.
- **Daily consolidated reminder**: `notify_pending_sprs` sends one reminder per instructor for missing Student Progress Reports from the most recent finalized flying day within its lookback window that still has an instructor to remind. This reduces noise for instructors who flew with multiple students in one day.
- **Weekly overdue escalation**: `notify_late_sprs` still handles unresolved reports once they become overdue.

Both commands give the instructor an in-app notification and, when the instructor has an email address, an email. An instructor without an address gets the notification alone. The shared rules are in `instructors/spr_reminders.py`.

### Pending SPR digest behavior

- **Recipient**: The flight instructor
- **Cadence**: Daily CronJob
- **Grouping**: One reminder per instructor per flight date
- **Source data**: Finalized logsheets only
- **Content**: Student list plus direct links to each report form and the instructor dashboard
- **Deduplication**: One reminder per instructor and flight date, recognised from the instructor's existing notification for that date (dismissed or not), for as long as that notification exists. A rerun sends nothing more. Notifications are deleted only when the `cleanup_old_notifications` command is run; it deletes those older than its `--days` (default 60), which is beyond the default 30-day lookback, so afterwards only a run aimed at an older date could remind again. `--resend` overrides the check
- **One day per run**: Without `--flight-date` or `--days-ago` a run handles a single flying day, the most recent one with an instructor not yet reminded. An older day that also needs reminders waits for the next run. A scheduler's retry of a failed job is a run in this sense
- **Failed sends**: An email that raises an error while sending, or that the mail backend does not accept, leaves no notification for that instructor. The other instructors are still tried, the job exits non-zero naming the failures, and a later run that reaches that day retries them without repeating reminders already sent
- **A day whose sends all fail**: When a default run reminds nobody for its day because every send still owed for it failed (instructors reminded on an earlier run do not count), it goes on to the next day that needs reminders, in the same run, and repeats this until a day reminds somebody or none is left. A run therefore gets reminders out for at most one day, and a run in which every send fails tries every day in the lookback that needs reminders. Every later run that reaches the failing day tries it again and exits non-zero, until the report is filed, the address is corrected or the day passes out of the lookback. A run does not reach it when a newer day reminds somebody: the run ends at that day, and exits zero if no send failed there. An explicit `--flight-date` or `--days-ago` run never moves to another day, and neither does a run with `--resend`, which would otherwise repeat older days' reminders one after another. A run in which a send failed exits non-zero, and a scheduler's retry of it is another run (the root `k8s-cronjobs.yaml` sets `backoffLimit: 2`), so while a send keeps failing one scheduled slot can get reminders out for more than one older day, one per run. No reminder is duplicated by this

### Overdue SPR reminder behavior

- **Which reports**: Instruction flights on finalized logsheets, 7 to `--max-days` (default 30) days old on the day of the run, with no report filed. The day of the run is the club's local date
- **Levels**: By how long the report has been outstanding (days from the flight to the day of the run): NOTICE from 7 days, REMINDER from 14, WARNING from 21, URGENT from 25, and FINAL in the last 7 days of the look-back, `--max-days` minus 6 up to `--max-days` (24 to 30 with the default), which takes precedence over the others. With the default look-back URGENT therefore does not occur; it needs `--max-days` of 32 or more. On the weekly schedule each report is FINAL on the last run that includes it. `--max-days` below 7 is refused, because no report younger than 7 days is overdue. `utils/README_CronJobs.md` has the details
- **Wording**: The email groups reports under headings such as "outstanding for 14 or more days" and gives each flight's date and how many days ago it was. The in-app notification says how many reports are overdue and states no duration
- **Grouping**: One reminder per instructor listing all their overdue reports by escalation level
- **Cadence**: A run reminds every instructor who still has an overdue report, except as held back under Deduplication. One weekly run never holds back the next
- **Deduplication**: A reminder is not repeated within 12 hours while the instructor's overdue reports and their levels are unchanged. This is meant for retries and reruns, and it applies to any run: a run by hand (or with `--resend`) less than 12 hours before a scheduled run holds that scheduled run's reminder back for an instructor whose reports and levels are unchanged. A new overdue report or a higher level is not held back and is sent by the next run; so is a shorter list after one of several reports is completed. `--resend` overrides the hold
- **Cleanup**: Completing the last overdue report dismisses these notifications (`instructors.signals`), and they are not displayed once nothing is overdue (`notifications.services`). Both recognise the reminder by `OVERDUE_SPR_NOTIFICATION_FRAGMENT` in its message
- **Failed sends**: An email that raises an error while sending, or that the mail backend does not accept, leaves no notification for that instructor. The other instructors are still tried and the job exits non-zero naming the failures. A rerun within the 12 hours retries the failures and does not repeat the reminders already sent, unless that instructor's overdue reports or levels have changed in the meantime. A run after the 12 hours, such as the next weekly run, reminds everybody again

### Timezone note

Both SPR reminder commands use club-local operational dates. The CronJobs still run on a UTC schedule, but the commands compute date boundaries using the club timezone configured in SiteConfiguration (`club_timezone`, IANA key such as `America/New_York`; UTC when there is no configuration). A club that never set `club_timezone` has the field's default, `UTC`, so its days are counted in UTC whatever the server's time zone: the overdue command's date window, the display of an overdue reminder and its dismissal all change day at the same instant, midnight UTC, which is the afternoon or evening before in the Americas.

This means the reminder date window aligns with the club's local calendar day rather than the server's. The same date decides whether an overdue reminder is still displayed (`instructors.utils.get_instructor_has_overdue_sprs`) and whether filing a report dismisses it (`instructors.signals`), so with the default `--max-days` those agree with the overdue command about which reports are overdue. Neither knows the `--max-days` a run was given; both use 30.

If `club_timezone` holds a value that is not a time zone, the overdue command fails with the error. The display logs the error and shows the member's notifications unfiltered, overdue reminders included, and filing a report logs the error with the instructor's and the report's primary keys; the save of the report is unaffected and the reminder stays undismissed.

### When emails are sent

- **After instruction report submission**: When an instructor submits an instruction report (new or updated), an email is sent to the student with the full report details.

- **Update indicator**: If the report is an update to an existing report, the email subject includes "Updated:" prefix and a prominent banner in the email body indicates this is an update to a previously submitted report.

### Email recipients

- **TO**: The student receives the instruction report email
- **CC**: The instructors list address is CC'd on the email: `settings.INSTRUCTORS_MAILING_LIST` if it is set to a full e-mail address, otherwise `instructors@<domain_name>`. The alias itself is CC'd and the mail server expands it. This allows the instructor team to stay informed of all instruction activities.

### Email content

The instruction report email includes:
- Report date and instructor name
- New qualifications awarded (if any) with expiration dates
- Lesson scores with score descriptions
- Instructor notes/essay
- Link to the student's training logbook
- Score legend explaining the rating system (1-4 and !)

### Configuration

Email delivery is automatic and requires no configuration beyond:
1. Valid SiteConfiguration with `domain_name` set (used for from address and URLs)
2. Optional: `INSTRUCTORS_MAILING_LIST` setting to override the CC address

### Implementation

- **Utility function**: `instructors/utils.py::send_instruction_report_email()`
- **Templates**: `instructors/templates/instructors/emails/instruction_report.html` and `.txt`
- **View integration**: Called from `fill_instruction_report()` view after successful save
- **Tests**: `instructors/tests/test_instruction_report_email.py`

## Deduplication rules

This section is about the notifications created by the signal receivers in `instructors/signals.py` (instruction reports, ground instruction, qualifications and badges). The SPR reminder commands follow the rules in "Instructor SPR Reminder Flow" above instead.

The signal receivers use a simple message-based dedupe: if an undismissed notification exists for the same user with an identical message, a new notification is not created. Messages include instructor/date context so multiple instructors creating records for the same student on the same day will produce distinct messages.

This avoids schema changes while still preventing immediate duplicates.

## Why we anchor to the instruction-record page

Earlier the notification linked to the instruction-report detail view (which in the UI is shown inside a modal). The modal does not include the site's full `base.html` chrome, CSS or JavaScript, so following that link produced a raw, unstyled page. Linking to the member instruction-record page with an anchor ensures the student sees the record within the full site layout.

## Tests and behavior

- Unit tests live in `instructors/tests/test_instructor_notifications.py` and assert notification creation and dedupe behavior.
- The tests explicitly call the signal handlers in order to avoid import ordering issues during test collection; the handlers are also registered via the app's `ready()` lifecycle.

If you change the notification text or link format, update the tests accordingly.
