"""
Send pre-operation duty email with HTML formatting.

This management command sends a nicely formatted HTML email to the duty crew
with information about:
- Assigned crew members
- Students requesting instruction
- Members planning to fly (ops intent)
- Grounded aircraft
- Upcoming maintenance deadlines

Each duty crew member receives an individual email with an ICS calendar attachment
for their specific duty role. Signed-up flyers (students requesting instruction,
members with ops intent, and confirmed reservation participants) receive their own
dedicated participant email with a generic Flying Day ICS.
"""

from datetime import datetime, timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.template.loader import render_to_string

from duty_roster.models import (
    DutyAssignment,
    GliderReservation,
    InstructionSlot,
    OpsIntent,
)
from duty_roster.utils.ics import generate_ops_day_ics, generate_preop_ics
from logsheet.models import MaintenanceDeadline, MaintenanceIssue
from siteconfig.models import SiteConfiguration
from siteconfig.timezone_utils import get_club_today
from siteconfig.utils import get_role_title
from utils.email import enforce_noreply_from_email, get_dev_mode_info
from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.url_helpers import build_absolute_url, get_canonical_url


class Command(BaseCronJobCommand):
    job_name = "send_duty_preop_emails"
    help = "Send pre-op duty email showing grounded aircraft, students, and upcoming maintenance"

    def add_arguments(self, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--date", type=str, help="Target date for pre-op report (YYYY-MM-DD)"
        )

    def execute_job(self, *args, **options):
        # Show dev mode status
        if settings.EMAIL_DEV_MODE:
            redirect_to = settings.EMAIL_DEV_MODE_REDIRECT_TO
            if redirect_to:
                self.stdout.write(
                    self.style.WARNING(
                        f"EMAIL DEV MODE ENABLED - All emails will be redirected to: {redirect_to}"
                    )
                )
            else:
                self.stdout.write(
                    self.style.ERROR(
                        "EMAIL DEV MODE ENABLED but EMAIL_DEV_MODE_REDIRECT_TO is not set! "
                        "Emails will fail to send."
                    )
                )

        # Determine target date
        if options["date"]:
            try:
                target_date = datetime.strptime(options["date"], "%Y-%m-%d").date()
            except ValueError:
                self.stdout.write(
                    self.style.ERROR("Invalid date format. Use YYYY-MM-DD.")
                )
                return
        else:
            target_date = get_club_today() + timedelta(days=1)

        self.stdout.write(
            self.style.NOTICE(f"Generating pre-op report for {target_date}")
        )

        # Get the duty assignment — send for both regular scheduled days and
        # confirmed ad-hoc days (is_scheduled=False, is_confirmed=True).
        # Unconfirmed ad-hoc days (is_confirmed=False) are excluded.
        try:
            assignment = DutyAssignment.objects.get(
                Q(date=target_date)
                & (Q(is_scheduled=True) | Q(is_scheduled=False, is_confirmed=True))
            )
        except DutyAssignment.DoesNotExist:
            self.stdout.write(
                "No ops for this date (no scheduled or confirmed ad-hoc assignment found)."
            )
            return

        # Build crew list with role information for personalized emails
        crew_with_roles = self._get_crew_with_roles(assignment)

        if not crew_with_roles:
            self.stdout.write(
                self.style.WARNING(
                    "No valid email addresses for duty crew. Email not sent."
                )
            )
            return

        # Get site configuration
        config = SiteConfiguration.objects.first()
        site_url = get_canonical_url()

        # Build context for templates
        context = self._build_context(assignment, target_date, config, site_url)

        # Collect participant recipient emails from students, ops intent members,
        # and confirmed glider reservations.
        crew_emails = [member.email for member, _ in crew_with_roles]
        participant_emails = []
        for slot in context.get("instruction_requests", []):
            if slot.student and slot.student.email:
                participant_emails.append(slot.student.email)
        for intent in context.get("ops_intents", []):
            if intent.member and intent.member.email:
                participant_emails.append(intent.member.email)
        for reservation in context.get("reservations", []):
            if reservation.member and reservation.member.email:
                participant_emails.append(reservation.member.email)
        # Remove duplicates and any emails already in crew_emails
        participant_emails = sorted(set(participant_emails) - set(crew_emails))

        if self.dry_run:
            self.stdout.write(
                f"Would send pre-op emails to {len(crew_with_roles)} crew "
                f"and {len(participant_emails)} participants for {target_date}."
            )
            return

        # Render templates — two variants: crew (default) and participant.
        # Participant emails use the same template but with is_participant=True
        # so the greeting and reminder wording is appropriate for non-crew members.
        html_message = render_to_string("duty_roster/emails/preop_email.html", context)
        text_message = render_to_string("duty_roster/emails/preop_email.txt", context)
        participant_context = {**context, "is_participant": True}
        participant_html_message = render_to_string(
            "duty_roster/emails/preop_email.html", participant_context
        )
        participant_text_message = render_to_string(
            "duty_roster/emails/preop_email.txt", participant_context
        )

        # Normalize sender via shared helper so this direct EmailMultiAlternatives
        # path stays consistent with utils.email.send_mail callers.
        default_from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "")
        from_email = enforce_noreply_from_email(
            default_from_email
            if default_from_email and "@" in default_from_email
            else (
                f"noreply@{config.domain_name}" if config and config.domain_name else ""
            )
        )

        subject = f"Pre-Ops Report for {target_date}"

        # Check dev mode
        dev_mode, redirect_list = get_dev_mode_info()

        try:
            # Send individual emails to each crew member with personalized ICS attachment
            for member, role_title in crew_with_roles:
                if not member.email:
                    continue

                # Generate ICS for this crew member's duty
                ics_content = generate_preop_ics(assignment, member, role_title)
                # Fallback to "crew" if role_title is None
                role_slug = (role_title or "Crew").lower().replace(" ", "-")
                ics_filename = f"duty-{target_date.isoformat()}-{role_slug}.ics"

                # Create email with attachment — no CC here; participants
                # receive their own dedicated email (see below).
                email = EmailMultiAlternatives(
                    subject=subject,
                    body=text_message,
                    from_email=from_email,
                    to=[member.email],
                )
                email.attach_alternative(html_message, "text/html")
                email.attach(ics_filename, ics_content, "text/calendar")

                # Apply dev mode if enabled
                if dev_mode and redirect_list:
                    email.subject = f"[DEV MODE] {subject} (TO: {member.email})"
                    email.to = redirect_list
                elif dev_mode and not redirect_list:
                    self.stderr.write(
                        self.style.ERROR(
                            f"DEV MODE is enabled but redirect_list is empty. Skipping email to {member.email} ({role_title}) for safety."
                        )
                    )
                    continue

                email.send(fail_silently=False)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Email sent to {member.email} ({role_title}) with ICS attachment"
                    )
                )

            # Send a dedicated email to each participant recipient (students, ops intent
            # members) with a generic "Flying Day" ICS rather than a crew-role
            # ICS that would show someone else's name.
            ics_flying_day = generate_ops_day_ics(target_date)
            ics_flying_filename = f"flying-day-{target_date.isoformat()}.ics"
            for participant_email in participant_emails:
                participant_email_obj = EmailMultiAlternatives(
                    subject=subject,
                    body=participant_text_message,
                    from_email=from_email,
                    to=[participant_email],
                )
                participant_email_obj.attach_alternative(
                    participant_html_message, "text/html"
                )
                participant_email_obj.attach(
                    ics_flying_filename, ics_flying_day, "text/calendar"
                )

                if dev_mode and redirect_list:
                    participant_email_obj.subject = (
                        f"[DEV MODE] {subject} (TO: {participant_email})"
                    )
                    participant_email_obj.to = redirect_list
                elif dev_mode and not redirect_list:
                    self.stderr.write(
                        self.style.ERROR(
                            f"DEV MODE is enabled but redirect_list is empty. Skipping participant email to {participant_email} for safety."
                        )
                    )
                    continue

                participant_email_obj.send(fail_silently=False)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Email sent to participant {participant_email} with flying day ICS"
                    )
                )

        except Exception as e:
            self.stdout.write(self.style.ERROR(f"Failed to send email: {e}"))
            raise

    def _get_crew_with_roles(self, assignment):
        """Get list of (member, role_title) tuples for crew members with emails."""
        crew_roles = [
            (assignment.instructor, get_role_title("instructor")),
            (assignment.surge_instructor, get_role_title("surge_instructor")),
            (assignment.tow_pilot, get_role_title("towpilot")),
            (assignment.surge_tow_pilot, get_role_title("surge_towpilot")),
            (assignment.duty_officer, get_role_title("duty_officer")),
            (
                assignment.assistant_duty_officer,
                get_role_title("assistant_duty_officer"),
            ),
        ]
        return [
            (member, role) for member, role in crew_roles if member and member.email
        ]

    def _build_context(self, assignment, target_date, config, site_url):
        """Build the template context with all required data."""

        # Get grounded aircraft
        grounded_gliders = MaintenanceIssue.objects.filter(
            glider__isnull=False, grounded=True, resolved=False
        ).select_related("glider")

        grounded_towplanes = MaintenanceIssue.objects.filter(
            towplane__isnull=False, grounded=True, resolved=False
        ).select_related("towplane")

        # Get expired maintenance deadlines (already past due on target date)
        expired_deadlines = (
            MaintenanceDeadline.objects.filter(
                due_date__lt=target_date,
            )
            .select_related("glider", "towplane")
            .order_by("due_date")
        )

        # Get upcoming maintenance deadlines (next 30 days from target date)
        upcoming_deadlines = (
            MaintenanceDeadline.objects.filter(
                due_date__gte=target_date,
                due_date__lte=target_date + timedelta(days=30),
            )
            .select_related("glider", "towplane")
            .order_by("due_date")
        )

        # Get students requesting instruction for this day
        instruction_requests = InstructionSlot.objects.filter(
            assignment=assignment,
            status__in=["pending", "confirmed", "waitlist"],
        ).select_related("student")

        # Get members who indicated they want to fly (ops intent)
        ops_intents = OpsIntent.objects.filter(date=target_date).select_related(
            "member", "glider"
        )

        # Get glider reservations for this day (Issue #410)
        reservations = GliderReservation.get_reservations_for_date(target_date)

        # Calculate days until target date for dynamic wording
        today = get_club_today()
        days_until = (target_date - today).days

        # Get role titles from site config
        context = {
            # Date and site info
            "target_date": target_date,
            "days_until": days_until,
            "club_name": config.club_name if config else "Soaring Club",
            "club_nickname": config.club_nickname if config else "",
            "club_logo_url": self._get_logo_url(config, site_url),
            "site_url": site_url,
            "duty_roster_url": build_absolute_url(
                "/duty_roster/calendar/", canonical=site_url
            ),
            # Duty crew
            "instructor": assignment.instructor,
            "surge_instructor": assignment.surge_instructor,
            "tow_pilot": assignment.tow_pilot,
            "surge_tow_pilot": assignment.surge_tow_pilot,
            "duty_officer": assignment.duty_officer,
            "assistant_duty_officer": assignment.assistant_duty_officer,
            # Role titles
            "instructor_title": get_role_title("instructor"),
            "surge_instructor_title": get_role_title("surge_instructor"),
            "towpilot_title": get_role_title("towpilot"),
            "surge_towpilot_title": get_role_title("surge_towpilot"),
            "duty_officer_title": get_role_title("duty_officer"),
            "assistant_duty_officer_title": get_role_title("assistant_duty_officer"),
            # Students and members
            "instruction_requests": instruction_requests,
            "ops_intents": ops_intents,
            "reservations": reservations,
            # Maintenance
            "grounded_gliders": grounded_gliders,
            "grounded_towplanes": grounded_towplanes,
            "expired_deadlines": expired_deadlines,
            "upcoming_deadlines": upcoming_deadlines,
        }

        return context

    def _get_logo_url(self, config, site_url):
        """Get the club logo URL, or None if not configured."""
        if config and config.club_logo:
            logo_url = config.club_logo.url
            # If it's already an absolute URL (e.g., from cloud storage), use as-is
            if logo_url.startswith(("http://", "https://")):
                return logo_url
            # Otherwise, prepend site_url for relative paths
            return f"{site_url.rstrip('/')}{logo_url}"
        return None
