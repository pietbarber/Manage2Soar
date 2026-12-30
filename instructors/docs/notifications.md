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

- **Immediate in-app reminder on landed flight**: `logsheet.signals.notify_instructor_on_flight_created()` creates a dashboard notification when an instruction flight lands, one per instructor and flight date. This remains the fastest in-product cue that a report is needed. It is a separate notification from the consolidated notice below and is not retired with it.
- **Daily consolidated reminder**: `notify_pending_sprs` sends one email per instructor for missing Student Progress Reports from every finalized flying day within its lookback window that still has an instructor to remind. This reduces noise for instructors who flew with multiple students, or on several days.
- **Weekly overdue escalation**: `notify_late_sprs` still handles unresolved reports once they become overdue.

Both commands keep one consolidated in-app notice per instructor up to date and, when a reminder is due and the instructor has an email address, send an email. The notice does not depend on the email: an instructor whose address is missing, blank, malformed or refused still has it, and so does one whose email was not attempted. The shared rules are in `instructors/spr_reminders.py`, and what has been communicated is recorded in two models, `SPRReminderState` (per instructor) and `SPRReminderObligation` (per instructor, student and flight date).

### The consolidated in-app notice

- **One per instructor**: Both commands write the same notice. It lists every report the instructor still owes for a flight in the look-back (`--max-days`, default 30), pending and overdue together, oldest first and up to ten by name, and shows the highest escalation level among the overdue ones. A weekly run updates it; it does not add another
- **Kept current**: Each run of either command first refreshes every instructor's current notice, so a report that was added to a logsheet, aged to another level or left the look-back shows up at the next run, daily where `notify_pending_sprs` is scheduled. Saving an `InstructionReport` refreshes the instructor's notice at once
- **An instructor who owes a report and has no notice**: Each run of either command also writes a notice, with no email, for an instructor who owes a report in the look-back and has no notice linked: before their first reminder, after the notice was retired because nothing was outstanding, or after its row was deleted. So a report that becomes outstanding again (a logsheet returned to revision and finalized again, a filed report deleted, a flight added after the instructor had filed the day's other reports) brings the notice back at the next run. An instructor who dismissed their notice gets a fresh one only for a report that has never been in a notice; a report already shown in the dismissed notice does not bring one back
- **Retired automatically**: When nothing is outstanding the notice is dismissed. The display also leaves it out as soon as nothing is outstanding, before any run or report has retired it (`notifications.services`)
- **Dismissed by the member**: A notice the instructor dismissed stays dismissed while reports are filed, through runs that have no reminder due for them, and through retries of a pending email that failed. A fresh notice is written when a reminder newly falls due: the first time `notify_pending_sprs` handles a flight date for them, each overdue run more than 12 hours after the reminder was last raised (every weekly run, also when the notice was dismissed only hours before it, unless `notify_pending_sprs` raised the same reports within the 12 hours before it; and a retry of a failed overdue email that comes that late), or `--resend`. A report that has never been in a notice also brings a fresh one, as above
- **Display window**: Each reminder that newly falls due moves the notice's date to that moment, with or without an email address, so a notice that is still current does not leave the 30-day display window. Whether a reminder newly falls due is read from `SPRReminderObligation.raised_at`, which is stamped on those occasions even when no notice results (a `--flight-date` outside the look-back with nothing else outstanding)
- **Dates in the text**: Flight dates are written as "1 Dec 2026", never as ISO dates. `logsheet.signals` treats any undismissed notification that contains a flight's ISO date as its own "instruction flight to complete a report" notification for that day and then writes none; with ISO dates the notice would suppress it
- **What is recorded**: `SPRReminderState` links the notice and records the last accepted email and the failures since. `SPRReminderObligation` records, per report, when it first appeared in the notice, when a reminder listing it last fell due, when it was emailed as pending, and the level at which it was last emailed as overdue and when. These rows are kept after the report is filed and are not shown to members. `SPRReminderState` can be read, not edited, in the Django admin, where the list puts instructors with failures first, latest failure at the top, and can be filtered on having failures and on the permanent hold
- **Text-based reminders**: Reminders written before the consolidated notice existed are recognised by their text (`OVERDUE_SPR_NOTIFICATION_FRAGMENT`, `PENDING_SPR_NOTIFICATION_FRAGMENT`), which the consolidated notice does not contain. All of an instructor's are dismissed whenever a refresh leaves the instructor with a current notice, by a run or by the save of a report. A text-based pending reminder, dismissed or not, counts as the reminder for its flight date for as long as the row exists. A text-based overdue one is hidden and dismissed once nothing is overdue
- **The first runs after the upgrade**: The first run of either command writes the consolidated notice for every instructor who owes a report in the look-back, and dismisses their text-based reminders. That step sends no email; the run then goes on to its reminders as usual. A text-based overdue reminder does not hold back an email, so the first overdue run emails every instructor with an overdue report, including one reminded less than 12 hours before. The first pending run does not email an instructor about a date they have a text-based pending reminder for. A date they were emailed about only as overdue before the upgrade has no recorded email, so the first pending run emails about it once if it is still within `--max-days`

### Email failures

- **What counts**: An `smtplib.SMTPException` or an `OSError` raised by the send (connection, time-out and name-resolution errors are `OSError`), and a mail backend that reports nothing sent. Any other exception is not a mail failure: nothing is recorded against the address, the instructor and the place it was raised are logged, the run goes on with the other instructors and exits non-zero at the end saying how many there were
- **Failed sends**: The failure is recorded and logged. The notice stays, the other instructors are still tried, and the job exits non-zero naming the failures, so the scheduler retries. A retry does not write a second notice or repeat emails already accepted. When two or more sends failed and all with the same error class, the job's error says so once and points at the mail backend. This covers every failure except a refused recipient (below), including 4xx codes and 5xx codes that are not about the recipient (a refused sender, failed authentication, rejected message data): none of those ever puts an address on hold for 7 days
- **One failure per run**: A run attempts at most one email to an instructor whose send failed. `notify_pending_sprs` sends each instructor at most one email per run, however many flight dates it lists, so a run counts one failure
- **Temporary hold, applied by `notify_pending_sprs` only**: After three failed attempts in a row to the same address, each within 12 hours of the one before, the pending command makes no further attempt until 12 hours have passed since the last one, unless `--resend` is given. The hold stops any further run within those 12 hours: a rerun by hand, or the retries of a scheduler that allows more than two. With `backoffLimit: 2` the scheduled run and both retries all attempt, and three failed runs a day apart never reach the hold. There is one count for both commands: failed attempts of `notify_late_sprs` count towards it too. A failure that is not recorded (one that is not a refusal, to an address held for a refusal in the last 14 days; see the permanent hold below) does not count, so once the permanent hold has ended, such an address is attempted by every run that has a reminder due to it. A run that holds somebody back logs a warning, completes, and says in its output how many instructors were held and why. `notify_late_sprs` itself applies no such hold: it attempts the email whatever failures are recorded, so an outage during the daily job cannot cost an instructor the weekly email
- **Permanent hold**: An address on the permanent hold is not tried by either command until the run scheduled 7 days after the failure (`PERMANENT_HOLD`; the hold is applied 12 hours short of 7 days so that this run is the one that tries again), unless the address changes or `--resend` is given. Being on it is reported in the job output and the log and does not make the job exit non-zero. Two things put an address there. An address that does not validate goes on it at once; it is never sent to the mail server. A recipient refused by the mail server with a 5xx code (`smtplib.SMTPRecipientsRefused`) goes on it only at the end of the run, and only if that run had at least one email accepted, or if the address's record still had it held for a refusal no more than 14 days old when the run tried it (the attempt after the hold has ended, or `--resend`), or if it was the only address refused in that run and the server had already refused it at least 12 hours before. That earlier refusal is forgotten when a failure for the address comes more than 14 days (`REFUSAL_MEMORY`) after the previous failure: a refusal after such a gap is a first one again. A refusal by the run that tries again after the hold starts the hold again whatever else that run did, so addresses already confirmed as refused do not make the job fail when their holds end together. A failure of another kind on that attempt (a time-out, a 4xx code) is logged and fails the job but is not recorded against the address, so the next refusal still starts the hold again; after 14 days without a refusal the address is treated like any other. The hold is one for both commands: an address put on it by the daily job is still held, and not emailed, at the next weekly run when that comes within the 6 days and 12 hours the hold lasts
- **Refusals that may be the mail server's fault**: A mail relay that refuses to relay answers every recipient with the same 5xx code. So nothing is put on the permanent hold while a run is going, and a recipient that was not already held, refused in a run that had no email accepted, is not held when it is that address's first refusal or one less than 12 hours after the first (an earlier refusal is forgotten when a failure comes more than 14 days after the previous failure, as above), or when the run refused anybody else as well: the refusal is recorded like any failed send, and the job exits non-zero saying how many recipients were refused and that the mail server may be at fault. Two or more refusals in a run with nothing accepted never hold anybody who was not held before, however many days running; nobody is held for these refusals until a run has an email accepted. The scheduler's retries and the next scheduled run try them again; a single address refused again by a run 12 hours or more after its first refusal then goes on the hold. A run that is killed before its end holds nobody: an address that was on the hold and was refused again in it is left as an ordinary refusal, which the next run tries once more. A refusal counts towards the temporary hold like any failure, which ends before the next day's run
- **A mail server that cannot be reached**: After three sends in a row in one run have failed without an SMTP reply code (no connection, a time-out, a TLS or protocol error), the run attempts no further email. The remaining instructors still have their notice and nothing is recorded against their addresses, except that an address that does not validate is still put on the permanent hold, which needs no mail server; the job exits non-zero saying how many emails were not attempted
- **Starting again**: A changed address is tried at the next due reminder and the failure record is emptied the next time the instructor's row is written; an accepted email clears the record; `--resend` attempts the email whatever hold applies
- **Logging**: Log lines carry the instructor's primary key, the error's class name and its SMTP code when it has one, never the address, the error text or a traceback of the mail error. The address of the last failed attempt is stored in `SPRReminderState.failed_address` only, and is not shown in the admin list
- **What the output says about the notice**: A line about a failed, refused, held or unattempted email says whether the instructor has a current in-app notice. They have none when they dismissed it and this was a retry, or when a `--flight-date` outside the look-back was given and nothing of theirs is outstanding inside it
- **Never recorded as sent**: The email fields are written only after the mail backend accepted the message. Acceptance is not proof of arrival. If recording an accepted email fails, the log says that it was accepted but not recorded, and the next run sends it again

### Pending SPR digest behavior

- **Recipient**: The flight instructor
- **Cadence**: Daily CronJob
- **Grouping**: One email per instructor, covering every flying day the run handles for them, with a section to each day
- **Source data**: Finalized logsheets only
- **Content**: Student list plus direct links to each report form and the instructor dashboard
- **Deduplication**: An instructor is emailed once about a flight date. Once an email listing any of the instructor's reports from that date has been accepted, the date is done for them: a rerun sends nothing more for it, and a later email about a newer day does not list it again. An overdue email from `notify_late_sprs` that listed the date counts the same, so a date first emailed about as overdue is not emailed about as pending afterwards. The other order is not held back: a date of 7 days or more that is first emailed about as pending on the morning of the weekly run is listed in that day's overdue email as well, and after an outage that can be several dates at once. `--resend` overrides the check. For an instructor without an address the date is done once its reminder has been raised in the notice (`SPRReminderObligation.raised_at`)
- **Every eligible day in one run**: Without `--flight-date` or `--days-ago` a run handles every finalized flying day within `--max-days` (30 by default) that still has an instructor to remind, so days missed while the job was not running are caught up together. Each instructor gets one email listing their reports from the days still due for them. `--flight-date` and `--days-ago` name one day of any age, and the run handles that day alone. `--resend` without a date reminds everybody who has a report pending within `--max-days`, reminded or not
- **Overlapping runs**: Two runs at once (one forced past the job lock) take turns for each instructor, and the second sends nothing when the first covered every day it has for them. When the first covered only some, the second's email still lists all of its days
- **A report added later**: A report that becomes outstanding for a date the instructor has already been emailed about (a corrected logsheet) joins the in-app notice and causes no email. `notify_late_sprs` includes it once it is 7 days old, if one of its weekly runs falls while the date is still within its look-back
- **Failed sends**: See "Email failures" above. A failed send for one instructor does not delay the others. Later default runs retry it, unless a hold applies (above), with any newer day of theirs in the same email and without repeating emails already accepted, and exit non-zero while it fails, until the report is filed, the address is corrected, an overdue email listing the day is accepted or the day passes out of `--max-days`. A scheduler's retry of a failed job is such a run (the root `k8s-cronjobs.yaml` sets `backoffLimit: 2`)

### Overdue SPR reminder behavior

- **Which reports**: Instruction flights on finalized logsheets, 7 to `--max-days` (default 30) days old on the day of the run, with no report filed. The day of the run is the club's local date
- **Levels**: By how long the report has been outstanding (days from the flight to the day of the run): NOTICE from 7 days, REMINDER from 14, WARNING from 21, URGENT from 25, and FINAL in the last 7 days of the look-back, `--max-days` minus 6 up to `--max-days` (24 to 30 with the default), which takes precedence over the others. With the default look-back URGENT therefore does not occur; it needs `--max-days` of 32 or more. On the weekly schedule each report is FINAL on the last run that includes it. `--max-days` below 7 is refused, because no report younger than 7 days is overdue. `utils/README_CronJobs.md` has the details
- **Wording**: The email groups reports under headings such as "outstanding for 14 or more days" and gives each flight's date and how many days ago it was. The in-app notice says how many reports are outstanding, how many of them for 7 or more days, and the highest level
- **Grouping**: One email per instructor listing all their overdue reports by escalation level
- **Cadence**: A run emails every instructor who still has an overdue report, except as held back under Deduplication. One weekly run never holds back the next
- **Deduplication**: An email is not sent while every one of the instructor's overdue reports was emailed at its current level within the last 12 hours. This is meant for retries and reruns, and it applies to any run: a run by hand (or with `--resend`) less than 12 hours before a scheduled run holds that scheduled run's email back for an instructor whose reports and levels are unchanged. A new overdue report or a higher level is not held back and is emailed by the next run. Completing one of several reports changes nothing for the others: no email follows from it. `--resend` overrides the hold
- **Cleanup**: Completing a report updates the notice, and completing the last outstanding one dismisses it (`instructors.signals`)
- **Failed sends**: See "Email failures" above. Every run attempts the email unless the address is on the permanent hold or the run has stopped sending after three sends in a row without an SMTP reply code. A rerun within the 12 hours retries the failures and does not repeat the emails already accepted. A run after the 12 hours, such as the next weekly run, emails everybody again

### Timezone note

Both SPR reminder commands use club-local operational dates. The CronJobs still run on a UTC schedule, but the commands compute date boundaries using the club timezone configured in SiteConfiguration (`club_timezone`, IANA key such as `America/New_York`; UTC when there is no configuration). A club that never set `club_timezone` has the field's default, `UTC`, so its days are counted in UTC whatever the server's time zone: the commands' date windows, the display of the in-app notice and its dismissal all change day at the same instant, midnight UTC, which is the afternoon or evening before in the Americas.

This means the reminder date window aligns with the club's local calendar day rather than the server's. The same date decides which reports the in-app notice lists, whether it is still displayed (`instructors.utils.get_instructor_has_outstanding_sprs`) and whether filing a report dismisses it (`instructors.signals`), so with the default `--max-days` those agree with the commands about which reports are outstanding. Neither the display nor the filing of a report knows the `--max-days` a run was given; both use 30.

If `club_timezone` holds a value that is not a time zone, both commands fail with the error. The display logs the error and shows the member's notifications unfiltered, the SPR notice included, and filing a report logs the error with the instructor's and the report's primary keys; the save of the report is unaffected and the notice stays as it was.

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
