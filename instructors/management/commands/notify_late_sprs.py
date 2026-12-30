"""Scheduled job: remind instructors of overdue Student Progress Reports.

Uses ``instructors.utils.get_overdue_sprs`` to find instruction flights on
finalized logsheets, from 7 to ``--max-days`` (default 30) days old on the
day of the run, that have no matching ``InstructionReport``. The day of the
run is the club's date (``siteconfig.timezone_utils.get_club_today``), not
the server's. Each instructor found gets one in-app ``Notification`` and, if
they have an e-mail address, one e-mail with the flights grouped by
escalation level. The subject is prefixed for the ``URGENT`` and ``FINAL``
levels.

The level comes from the flight's age and ``--max-days``
(``get_spr_escalation_level``). A flight is ``FINAL`` when a run a week
later would no longer find it: from 24 days with the default of 30. Below
that it is ``NOTICE`` from 7 days, ``REMINDER`` from 14, ``WARNING`` from 21
and ``URGENT`` from 25. With the default there is therefore no ``URGENT``;
it needs ``--max-days`` of 32 or more. On the weekly schedule each flight
is ``FINAL`` on the last run that includes it. A run on any other day
labels a flight of that age ``FINAL`` as well.

Things to know before changing it:

- A run reminds each instructor who still has an overdue report. The
  command holds a reminder back only when the same instructor got one for
  the same reports at the same levels within ``OVERDUE_RESEND_WINDOW``,
  which covers a retry or a rerun by hand. The window is shorter than the
  interval between scheduled runs, so one scheduled run does not hold back
  the next; a run by hand inside the window before a scheduled run does.
  ``--resend`` overrides the hold. The rules, and how a reminder is
  recognised, are in ``instructors.spr_reminders``.
- The notification text comes from ``overdue_spr_message``, which builds it
  from ``OVERDUE_SPR_NOTIFICATION_FRAGMENT``; ``instructors.signals`` and
  ``notifications.services`` recognise these reminders by that fragment.
- An instructor with no e-mail address gets the notification alone; no send
  is attempted.
- The notification and the e-mail share a transaction. If an error is raised
  while sending, or the backend accepts nothing, the error is logged, that
  instructor is left without a notification, the others are still tried,
  and the command then raises ``CommandError``. A rerun inside the hold
  retries them and leaves the others alone, unless their overdue reports or
  levels have changed in the meantime or ``--resend`` is given. A run after
  the hold reminds everybody again.
- Any other error ends the run and propagates unchanged. When it is raised
  while reminding an instructor, such as one from rendering the e-mail, the
  command first logs who that was, the sends not accepted up to then and
  how many instructors it did not get to.
- With ``--dry-run`` the command logs who would be reminded and who would be
  held back, and neither sends mail nor creates notifications.
- ``--max-days`` below 7 raises ``CommandError`` before any flight is
  looked up, since no report younger than 7 days is overdue. From 7 to 13
  every reminder is ``FINAL``.
"""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import CommandError
from django.template.loader import render_to_string

from instructors.spr_reminders import (
    ALREADY_REMINDED,
    EMAILED,
    OVERDUE_RESEND_WINDOW,
    ReminderNotAccepted,
    deliver_spr_reminder,
    overdue_spr_message,
    overdue_spr_signature,
    overdue_spr_url,
    recent_overdue_spr_reminders,
    usable_email,
)
from instructors.utils import get_overdue_sprs, get_spr_final_from_days
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from utils.email import send_mail
from utils.email_helpers import get_absolute_club_logo_url
from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.url_helpers import build_absolute_url, get_canonical_url

RESEND_HOURS = int(OVERDUE_RESEND_WINDOW.total_seconds() // 3600)


class Command(BaseCronJobCommand):
    help = (
        "Notify instructors about overdue SPRs (Student Progress Reports): "
        "instruction flights 7 to --max-days days old with no report, labelled "
        "NOTICE/REMINDER/WARNING/URGENT from 7/14/21/25 days and FINAL in the "
        "last 7 days of the look-back, --max-days minus 6 up to --max-days "
        "(24 to 30 with the default)"
    )
    job_name = "notify_late_sprs"
    max_execution_time = timedelta(minutes=20)  # May need to process many flights

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--max-days",
            type=int,
            default=30,
            help=(
                "Maximum days to look back for flights needing SPRs (default: 30). "
                "Older flights are not reported. A flight in the last 7 days of "
                "the look-back, --max-days minus 6 up to --max-days (24 to 30 "
                "with the default), is at the FINAL level. Must be 7 or more: "
                "no report younger than 7 days is overdue"
            ),
        )
        parser.add_argument(
            "--resend",
            action="store_true",
            help=(
                "Remind again instructors who already got this same reminder "
                f"within the last {RESEND_HOURS} hours"
            ),
        )

    def execute_job(self, *args, **options):
        max_days = options.get("max_days", 30)
        if max_days < 7:
            # Such a look-back holds no overdue report, so the run would
            # report "No overdue SPRs found" whatever is outstanding.
            raise CommandError(
                f"--max-days must be 7 or more (got {max_days}): no report "
                "younger than 7 days is overdue, so a shorter look-back finds "
                "nothing"
            )
        as_of_date = get_club_today()
        cutoff_date = as_of_date - timedelta(days=max_days)

        self.log_info(f"Checking for overdue SPRs from flights since {cutoff_date}")
        overdue_sprs = get_overdue_sprs(max_days=max_days, as_of_date=as_of_date)

        if not overdue_sprs:
            self.log_info("No overdue SPRs found")
            return

        # Send notifications
        total_instructors = len(overdue_sprs)
        total_overdue_sprs = sum(len(sprs) for sprs in overdue_sprs.values())

        self.log_info(
            f"Found {total_overdue_sprs} overdue SPRs for {total_instructors} instructor(s)"
        )

        resend = bool(options.get("resend"))
        reminded, held_back, refused = [], [], []
        for position, (instructor, spr_data) in enumerate(overdue_sprs.items(), 1):
            if options.get("dry_run"):
                self._log_dry_run(instructor, spr_data, resend)
                continue
            try:
                outcome = self._send_notification(
                    instructor, spr_data, max_days=max_days, resend=resend
                )
            except ReminderNotAccepted as error:
                refused.append(instructor)
                # The primary key matches this line to the traceback that
                # deliver_spr_reminder logged.
                self.log_error(
                    f"Failed to notify {instructor.full_display_name} "
                    f"(pk={instructor.pk}): {error}"
                )
                continue
            except Exception as error:
                # Not a failed send: the run ends here. Say what it leaves
                # undone before the error goes up, because the summary below
                # is never reached. The error may come from before the
                # delivery, from its commit after the e-mail went, or from
                # the log line after it, hence "may not".
                not_accepted = (
                    ", ".join(i.full_display_name for i in refused) or "nobody"
                )
                self.log_error(
                    f"Stopped by {type(error).__name__} while reminding "
                    f"{instructor.full_display_name}; their reminder may not "
                    "have been sent or recorded. "
                    f"Not accepted before that: {not_accepted}. "
                    f"{total_instructors - position} instructor(s) were not "
                    "attempted"
                )
                raise
            if outcome == ALREADY_REMINDED:
                held_back.append(instructor)
            else:
                reminded.append(instructor)

        if options.get("dry_run"):
            self.log_info("No notifications sent (dry run mode)")
            return
        if held_back:
            self.log_info(
                f"{len(held_back)} instructor(s) already had this reminder within "
                f"the last {RESEND_HOURS} hours and were not reminded again"
            )
        if reminded:
            self.log_success(
                f"Sent overdue SPR notifications to {len(reminded)} instructor(s)"
            )
        if refused:
            raise CommandError(
                f"Overdue SPR reminders reached {len(reminded) + len(held_back)} of "
                f"{total_instructors} instructor(s). Not accepted for: "
                f"{', '.join(i.full_display_name for i in refused)}. "
                f"Running the job again within {RESEND_HOURS} hours retries "
                "them without repeating the reminders already sent, unless an "
                "instructor's overdue reports or their levels have changed or "
                "--resend is given."
            )

    def _log_dry_run(self, instructor, spr_data, resend):
        """Log what a real run would do for one instructor; changes nothing."""
        escalation_counts = {}
        for spr in spr_data:
            level = spr["escalation_level"]
            escalation_counts[level] = escalation_counts.get(level, 0) + 1
        escalation_summary = ", ".join(
            f"{count} {level}" for level, count in escalation_counts.items()
        )
        name = instructor.full_display_name
        signature = overdue_spr_signature(spr_data)
        if not resend and recent_overdue_spr_reminders(instructor, signature).exists():
            self.log_info(
                f"Would not notify {name} again: same reminder sent within the "
                f"last {RESEND_HOURS} hours ({escalation_summary})"
            )
            return
        channel = "" if usable_email(instructor) else ", in-app only (no e-mail)"
        self.log_info(
            f"Would notify {name} about {len(spr_data)} overdue SPRs "
            f"({escalation_summary}){channel}"
        )

    def _send_notification(self, instructor, spr_data, max_days, resend=False):
        """Remind one instructor of their overdue SPRs, in-app and by e-mail.

        ``max_days`` is the look-back ``spr_data`` was collected with; the
        e-mail states it, and the age from which a report is ``FINAL``.

        Returns the outcome from ``deliver_spr_reminder`` and lets its
        ``ReminderNotAccepted`` propagate; ``execute_job`` collects those.
        The e-mail is rendered before ``deliver_spr_reminder`` decides
        whether a reminder is owed, so a rendering error is raised here even
        for an instructor who would have been held back or has no address.
        """

        # Group SPRs by escalation level for better presentation
        escalation_groups = {}
        for spr in spr_data:
            level = spr["escalation_level"]
            if level not in escalation_groups:
                escalation_groups[level] = []
            escalation_groups[level].append(spr)

        # Determine overall urgency for subject line
        escalation_order = ["FINAL", "URGENT", "WARNING", "REMINDER", "NOTICE"]
        highest_urgency = "NOTICE"  # Default
        for level in escalation_order:
            if level in escalation_groups:
                highest_urgency = level
                break

        # Build subject with urgency prefix
        subject = (
            f"Student Progress Report Reminder - {len(spr_data)} Overdue Report(s)"
        )

        if highest_urgency == "FINAL":
            subject = f"FINAL NOTICE: {subject}"
        elif highest_urgency == "URGENT":
            subject = f"URGENT: {subject}"

        # Prepare template context
        config = SiteConfiguration.objects.first()
        canonical_base = get_canonical_url()
        instruction_reports_url = build_absolute_url(
            "/instructors/", canonical=canonical_base
        )

        # Format SPR data for templates
        formatted_escalation_groups = {}
        for level, sprs in escalation_groups.items():
            formatted_escalation_groups[level] = [
                {
                    "student_name": spr["student"].full_display_name,
                    "flight_date": spr["flight_date"].strftime("%A, %B %d, %Y"),
                    "days_outstanding": spr["days_outstanding"],
                }
                for spr in sprs
            ]

        context = {
            "instructor_name": instructor.full_display_name,
            "escalation_groups": formatted_escalation_groups,
            "highest_urgency": highest_urgency,
            "max_days": max_days,
            # Never below 7: no younger report is listed.
            "final_from_days": max(7, get_spr_final_from_days(max_days)),
            "club_name": config.club_name if config else "Soaring Club",
            "club_logo_url": get_absolute_club_logo_url(config),
            "instruction_reports_url": instruction_reports_url,
        }

        # Render email templates
        html_message = render_to_string(
            "instructors/emails/late_sprs_notification.html", context
        )
        text_message = render_to_string(
            "instructors/emails/late_sprs_notification.txt", context
        )

        # Build from email
        default_from = getattr(settings, "DEFAULT_FROM_EMAIL", "") or ""
        if "@" in default_from:
            domain = default_from.split("@")[-1]
            from_email = f"noreply@{domain}"
        elif config and config.domain_name:
            from_email = f"noreply@{config.domain_name}"
        else:
            from_email = "noreply@manage2soar.com"

        def send_email(address):
            return send_mail(
                subject=subject,
                message=text_message,
                from_email=from_email,
                recipient_list=[address],
                html_message=html_message,
                fail_silently=False,
            )

        signature = overdue_spr_signature(spr_data)
        outcome = deliver_spr_reminder(
            kind="overdue",
            instructor=instructor,
            message=overdue_spr_message(highest_urgency, len(spr_data)),
            url=overdue_spr_url(signature),
            already_reminded=lambda: recent_overdue_spr_reminders(
                instructor, signature
            ),
            send_email=send_email,
            resend=resend,
        )
        if outcome == ALREADY_REMINDED:
            return outcome
        how = "" if outcome == EMAILED else " in-app only (no e-mail address)"
        self.log_success(
            f"Notified {instructor.full_display_name} about "
            f"{len(spr_data)} overdue SPR(s){how}"
        )
        return outcome
