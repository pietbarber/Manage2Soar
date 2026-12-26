Notifications
=============

The notification that member managers used to receive when a member toggled
their `redact_contact` flag has been retired, together with the full-contact
redaction toggle (see `members/docs/redaction.md`). Nothing reads its
deduplication settings any more: the `REDACTION_NOTIFICATION_DEDUPE_MINUTES`
and `REDACTION_NOTIFICATION_DEDUPE_HOURS` settings and the
`SiteConfiguration.redaction_notification_dedupe_minutes` field. The field was
removed from the model and the admin in issue #1307.

Related: the Logsheet app creates instructor notifications for completed
instruction flights (see `logsheet/docs/signals.md`); those notifications are
deduplicated by `log_date` and route instructors to the instructors dashboard.

New: the `instructors` app now creates notifications for students and members when
instruction-related records are created or updated (InstructionReport, GroundInstruction,
MemberQualification, MemberBadge). See `instructors/docs/notifications.md` for details
on message format, dedupe behavior and link targets.

Display window
--------------
Members only see notifications from the last 30 days (rolling window, applied
to both the page-top block and the notifications page; expired records remain
in the database). See `notifications/docs/display-policy.md` for the full
policy and how it differs from database retention.
