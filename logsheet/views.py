"""Views for the logsheet app: daily operations, finances and equipment.

The main areas are the logsheet list, creation and management pages with
their flights (including the AJAX launch, landing and split endpoints); the
closeout and towplane closeout pages; the finance page and its CSV export;
member charges; commercial ride tickets; the personal charges and tow
logbook pages; flight split requests; the stats dump export; maintenance
issues and deadlines; towplane oil records; and the glider and towplane
logbooks. The offline sync endpoints are in ``logsheet.api``.

Finalization can be started from ``manage_logsheet`` and from
``manage_logsheet_finances``. Both call
``logsheet.services.finalize_logsheet_financials``, which does the writes
and, when billing is enabled, the posting. Reverting a logsheet to editable
is refused once it has flight-charge ledger entries.

Other side effects worth knowing before editing:

- Rendering the finance page of an unfinalized logsheet creates and
  re-syncs its ``LogsheetGuestPayment`` rows and drops those with no
  positive amount.
- A split change on a finalized logsheet becomes a ``FlightSplitRequest``
  with a queued e-mail instead of an edit. Accepting it calls
  ``billing.services.correct_flight_charges``; that path takes the books
  lock, then the billing period lock, then the request row, and the order
  matters.
- ``stats_dump_export_queue`` only creates a ``StatsDumpOutbox`` row; the
  ``process_stats_dump_outbox`` command builds the file.
- Saving a maintenance issue here triggers the e-mails and notifications in
  ``logsheet.signals``.
- ``Flight.save`` recomputes ``duration``, so a save with ``update_fields``
  that changes a launch or landing time has to list ``duration`` too.
"""

# AJAX endpoint to update split fields for a flight
import csv
import logging
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.http import (
    FileResponse,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseGone,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_time
from django.utils.html import format_html
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from billing.decorators import billing_app_required
from duty_roster.models import GliderReservation
from logsheet.permissions import has_logsheet_finance_access
from logsheet.stats_storage import private_stats_name, stats_dump_expired
from members.authorization import has_webmaster_compatibility_access
from members.decorators import active_member_required
from members.models import Member
from members.utils import is_active_member, is_kiosk_session
from siteconfig.models import (
    MembershipBillingRule,
    MembershipGliderRentalRule,
    SiteConfiguration,
)
from siteconfig.utils import get_member_name_ordering, get_role_title
from utils.csv import sanitize_csv_cell as _sanitize_csv_cell

from .forms import (
    CommercialTicketEditForm,
    CommercialTicketIssueForm,
    CreateLogsheetForm,
    FlightForm,
    LogsheetCloseoutForm,
    LogsheetDutyCrewForm,
    LogsheetTowplaneFormSet,
    MaintenanceIssueForm,
    MemberChargeForm,
    TowplaneCloseoutFormSet,
    TowplaneRentalChargeFormSet,
    get_active_members,
    get_active_members_with_role,
    get_roster_towplane_options,
    get_towplane_closeout_choices,
)
from .forms import rental_enabled as _rental_enabled
from .models import (
    MAINTENANCE_WARNING_HOURS,
    OIL_ADDITION_MAX_QUANTITY,
    OIL_ADDITION_QUANTUM,
    AircraftMeister,
    CloseoutOilReceipt,
    CommercialRide,
    CommercialTicket,
    Flight,
    FlightSplitRequest,
    Glider,
    Logsheet,
    LogsheetCloseout,
    LogsheetGuestPayment,
    LogsheetPayment,
    LogsheetTowplane,
    MaintenanceDeadline,
    MaintenanceIssue,
    MemberCharge,
    OilAddition,
    OilUnit,
    RevisionLog,
    StaleCloseoutOilEntry,
    StatsDumpOutbox,
    Towplane,
    TowplaneChargeScheme,
    TowplaneChargeTier,
    TowplaneCloseout,
    TowplaneRentalCharge,
)
from .permissions import has_logsheet_finance_access, has_stats_dump_export_access
from .services import finalize_logsheet_financials
from .utils.aircraft import get_available_gliders
from .utils.finalization_email import enqueue_finalization_summary_email_job
from .utils.flight_charges import effective_rental_cost as _effective_rental_cost
from .utils.flight_charges import (
    get_billing_allocations,
    quantize_currency,
    split_flight_costs,
)
from .utils.split_email import queue_split_email
from .utils.tow_logbook import (
    TOW_LOGBOOK_ESTIMATED_HOBBS_PER_TOW,
    TOW_LOGBOOK_ESTIMATED_TACH_PER_TOW,
    get_tow_logbook_data,
)


def _parse_log_date_value(raw_value, fallback_date):
    """Parse YYYY-MM-DD safely and return *fallback_date* on failure."""
    if not raw_value:
        return fallback_date
    try:
        return datetime.strptime(str(raw_value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return fallback_date


logger = logging.getLogger(__name__)


class _CSVBuffer:
    """Minimal write-only buffer used by csv.writer for streaming responses."""

    def write(self, value):
        return value


def _can_issue_commercial_ticket(user):
    return bool(
        getattr(user, "duty_officer", False) or has_logsheet_finance_access(user)
    )


def _missing_towplane_pricing_setup(limit=3):
    """Return a short list of active towplanes with no charge scheme configured.

    Towplanes with a charge scheme but no active tiers are valid (hookup-fee-only
    pricing is supported); only towplanes with no charge_scheme at all are flagged.
    """
    # Fetch limit+1 so we can reliably detect whether more results exist beyond
    # the display limit (len == limit after slicing does NOT imply overflow).
    rows = list(
        Towplane.objects.filter(is_active=True, charge_scheme__isnull=True).order_by(
            "name", "n_number"
        )[: limit + 1]
    )
    if not rows:
        return ""

    has_more = len(rows) > limit
    display = rows[:limit]
    names = ", ".join(f"{tp.name} ({tp.n_number})" for tp in display)
    suffix = ", ..." if has_more else ""
    return f" Active towplanes with no charge scheme configured: {names}{suffix}."


def _flight_form_setup_error_message(
    exc, *, unexpected=False, site_config_missing=False
):
    """Build a user-facing setup error message for flight form initialization.

    Never include exc details in the returned string — those are logged server-side
    to avoid information exposure (CWE-209 / CodeQL python/stack-trace-exposure).
    The caller is responsible for logging unexpected exceptions via logger.exception.

    Args:
        exc: The caught exception (used only for server-side logging).
        unexpected: True when the exception is not ImproperlyConfigured.
        site_config_missing: True when SiteConfiguration.objects.first() is None;
            detected by the caller via a direct DB check, not by parsing exc.args.
    """
    try:
        suffix = _missing_towplane_pricing_setup()
    except Exception:
        # If the hint query itself fails (e.g., DB connection issue that triggered
        # the original FlightForm error), swallow it gracefully so the caller's
        # JSON/flash-message error handling is not bypassed.
        logger.warning(
            "Could not retrieve towplane pricing hint for error message.",
            exc_info=True,
        )
        suffix = ""
    if unexpected:
        return (
            "Flight form could not be loaded due to an unexpected server error. "
            "An admin should check the server logs, Site Configuration, and towplane charge tiers."
            + suffix
        )
    if site_config_missing:
        logger.warning(
            "FlightForm init failed: SiteConfiguration row is missing for this tenant."
        )
        return (
            "Flight form setup is incomplete: Site Configuration is missing. "
            "An admin should create it in Admin > Siteconfig > Site Configuration."
            + suffix
        )
    # ImproperlyConfigured with an unrecognised cause — log detail, show generic text.
    logger.exception("FlightForm setup error (ImproperlyConfigured): %s", exc)
    return (
        "Flight form setup is incomplete due to a configuration error. "
        "An admin should check the server logs and Site Configuration." + suffix
    )


@active_member_required
def issue_commercial_ticket(request):
    config = SiteConfiguration.objects.first()
    if not (config and config.commercial_rides_enabled):
        messages.error(request, "Commercial rides are currently disabled.")
        return redirect("logsheet:index")

    if not _can_issue_commercial_ticket(request.user):
        return render(request, "403.html", status=403)

    if request.method == "POST":
        form = CommercialTicketIssueForm(request.POST)
        if form.is_valid():
            try:
                issued_ticket = CommercialTicket.issue_next_available(
                    entered_by=request.user,
                    ride_type=form.cleaned_data["ride_type"],
                    amount_paid=form.cleaned_data["amount_paid"],
                    gift_certificate_number=form.cleaned_data[
                        "gift_certificate_number"
                    ],
                    gift_certificate_expires_on=form.cleaned_data[
                        "gift_certificate_expires_on"
                    ],
                    remarks=form.cleaned_data["remarks"],
                )
            except ValidationError as exc:
                message = get_validation_message(exc)
                form.add_error(None, message)
                messages.error(request, message)
            else:
                messages.success(
                    request,
                    f"Commercial ticket {issued_ticket.ticket_number} issued successfully.",
                )
                return redirect(reverse("logsheet:issue_commercial_ticket"))
    else:
        form = CommercialTicketIssueForm()

    recent_tickets = CommercialTicket.objects.select_related("entered_by", "flight")[
        :20
    ]

    return render(
        request,
        "logsheet/issue_commercial_ticket.html",
        {
            "form": form,
            "recent_tickets": recent_tickets,
        },
    )


@active_member_required
def commercial_ticket_register(request):
    config = SiteConfiguration.objects.first()
    if not (config and config.commercial_rides_enabled):
        messages.error(request, "Commercial rides are currently disabled.")
        return redirect("logsheet:index")

    if not _can_issue_commercial_ticket(request.user):
        return render(request, "403.html", status=403)

    tickets_qs = CommercialTicket.objects.select_related(
        "entered_by", "flight", "flight__logsheet"
    )
    paginator = Paginator(tickets_qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "logsheet/commercial_ticket_register.html",
        {
            "tickets": page_obj.object_list,
            "page_obj": page_obj,
        },
    )


@active_member_required
def commercial_ticket_detail(request, pk):
    config = SiteConfiguration.objects.first()
    if not (config and config.commercial_rides_enabled):
        messages.error(request, "Commercial rides are currently disabled.")
        return redirect("logsheet:index")

    if not _can_issue_commercial_ticket(request.user):
        return render(request, "403.html", status=403)

    ticket = get_object_or_404(
        CommercialTicket.objects.select_related(
            "entered_by", "flight", "flight__logsheet"
        ),
        pk=pk,
    )
    is_modal = request.headers.get("HX-Request") == "true"
    template_name = (
        "logsheet/commercial_ticket_detail_content.html"
        if is_modal
        else "logsheet/commercial_ticket_detail.html"
    )
    return render(
        request,
        template_name,
        {
            "ticket": ticket,
            "is_modal": is_modal,
        },
    )


@active_member_required
def edit_commercial_ticket(request, pk):
    config = SiteConfiguration.objects.first()
    if not (config and config.commercial_rides_enabled):
        messages.error(request, "Commercial rides are currently disabled.")
        return redirect("logsheet:index")

    if not _can_issue_commercial_ticket(request.user):
        return render(request, "403.html", status=403)

    ticket = get_object_or_404(CommercialTicket, pk=pk)
    if ticket.status != CommercialTicket.Status.AVAILABLE:
        return HttpResponseForbidden("Only available tickets can be edited.")

    if request.method == "POST":
        form = CommercialTicketEditForm(request.POST, instance=ticket)
        if form.is_valid():
            form.save()
            messages.success(
                request, f"Commercial ticket {ticket.ticket_number} updated."
            )
            return redirect("logsheet:commercial_ticket_register")
    else:
        form = CommercialTicketEditForm(instance=ticket)

    return render(
        request,
        "logsheet/edit_commercial_ticket.html",
        {
            "form": form,
            "ticket": ticket,
        },
    )


# Re-exported for backward compatibility; canonical definition lives in utils.csv


def _format_charge_csv_number(value):
    """Format Decimal-like values for CSV with trimmed trailing zeros."""
    decimal_value = Decimal(str(value or Decimal("0.00"))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    normalized = format(decimal_value.normalize(), "f")
    if "." not in normalized:
        return normalized
    return normalized.rstrip("0").rstrip(".")


def _csv_customer_name(member):
    """Return customer name as 'Last, First' with sensible fallbacks."""
    if not member:
        return "Unknown"

    first = (member.first_name or "").strip()
    last = (member.last_name or "").strip()
    if first and last:
        return f"{last}, {first}"
    if last:
        return last
    if first:
        return first
    return (member.username or "Unknown").strip()


def _render_flight_form(
    request,
    form,
    logsheet,
    *,
    mode=None,
    flight=None,
    club_gliders=None,
    club_private=None,
    inactive_gliders=None,
    commercial_rides_enabled=None,
    towplane_pilot_map=None,
):
    """Render the edit_flight_form.html for AJAX or non-AJAX requests."""
    ctx = {
        "form": form,
        "flight": flight,
        "logsheet": logsheet,
        "mode": mode,
        "club_gliders": club_gliders,
        "club_private": club_private,
        "inactive_gliders": inactive_gliders,
        "commercial_rides_enabled": commercial_rides_enabled,
        "towplane_pilot_map": towplane_pilot_map or {},
    }
    return render(request, "logsheet/edit_flight_form.html", ctx)


def _render_flight_form_error(
    request,
    form,
    logsheet,
    *,
    mode=None,
    flight=None,
    club_gliders=None,
    club_private=None,
    inactive_gliders=None,
    commercial_rides_enabled=None,
    towplane_pilot_map=None,
):
    """Render the edit_flight_form.html with status=400 for AJAX or non-AJAX."""
    ctx = {
        "form": form,
        "flight": flight,
        "logsheet": logsheet,
        "mode": mode,
        "club_gliders": club_gliders,
        "club_private": club_private,
        "inactive_gliders": inactive_gliders,
        "commercial_rides_enabled": commercial_rides_enabled,
        "towplane_pilot_map": towplane_pilot_map or {},
    }
    return render(
        request,
        "logsheet/edit_flight_form.html",
        ctx,
        status=400,
    )


def _csv_glider_product_name(glider):
    """Return stable glider Product/Service label for treasurer CSV exports.

    Product naming is competition-number first (for example `321K`), with
    model fallback (for example `Discus`) when no competition number is set.
    """
    if not glider:
        return "Glider"

    competition_number = (glider.competition_number or "").strip().upper()
    model = (glider.model or "").strip()
    return _sanitize_csv_cell(competition_number or model or "Glider")


def _csv_towplane_product_name(towplane):
    """Return stable towplane Product/Service label for treasurer CSV exports."""
    if not towplane:
        return "Towplane"

    name = (towplane.name or "").strip()
    return _sanitize_csv_cell(name or "Towplane")


def _member_flight_charge_breakdown(flight, member):
    """Return (tow, rental, instruction, total) owed by `member` for a flight."""
    if flight.commercial_ride:
        return Decimal("0.00"), Decimal("0.00"), Decimal("0.00"), Decimal("0.00")

    # Prefer locked-in actual values for finalized logsheets.
    # For instruction fees, finalized legacy rows with NULL snapshot should
    # remain historically zero rather than recalculating from current rules.
    if flight.logsheet.finalized and flight.tow_cost_actual is not None:
        tow_base = flight.tow_cost_actual
    else:
        tow_base = flight.tow_cost_calculated or Decimal("0.00")

    rental_base = _effective_rental_cost(flight) or Decimal("0.00")

    if flight.logsheet.finalized:
        instruction_base = flight.instruction_fee_actual or Decimal("0.00")
    else:
        instruction_base = flight.instruction_fee_calculated or Decimal("0.00")

    allocations = split_flight_costs(
        flight.pilot,
        flight.split_with,
        flight.split_type,
        tow_base,
        rental_base,
        instruction_base,
    )
    member_alloc = allocations.get(
        member,
        {
            "tow": Decimal("0.00"),
            "rental": Decimal("0.00"),
            "instruction": Decimal("0.00"),
        },
    )

    owed_tow = quantize_currency(member_alloc["tow"])
    owed_rental = quantize_currency(member_alloc["rental"])
    owed_instruction = quantize_currency(member_alloc.get("instruction"))
    total = quantize_currency(owed_tow + owed_rental + owed_instruction)
    return owed_tow, owed_rental, owed_instruction, total


def _get_personal_charge_data(member, start_date):
    """Build per-flight and misc-charge rows for a member from start_date onward."""
    flights = (
        Flight.objects.filter(logsheet__log_date__gte=start_date)
        .exclude(commercial_ride=True)
        .filter(Q(pilot=member) | Q(split_with=member))
        .select_related(
            "logsheet",
            "glider",
            "pilot",
            "split_with",
            "towplane",
            "towplane__charge_scheme",
        )
        .prefetch_related("towplane__charge_scheme__charge_tiers")
        .order_by("-logsheet__log_date", "-launch_time", "-pk")
    )

    # Avoid per-flight SiteConfiguration lookups when non-finalized flights
    # use tow_cost_calculated / rental_cost and retrieve-waiver rules.
    site_config = SiteConfiguration.objects.first()

    flight_rows = []
    for flight in flights:
        flight._site_config_cache = site_config
        if flight.towplane_id:
            try:
                charge_scheme = flight.towplane.charge_scheme
            except TowplaneChargeScheme.DoesNotExist:
                charge_scheme = None

            if charge_scheme and not hasattr(charge_scheme, "_active_charge_tiers"):
                charge_scheme._active_charge_tiers = sorted(
                    [
                        tier
                        for tier in charge_scheme.charge_tiers.all()
                        if tier.is_active
                    ],
                    key=lambda tier: tier.altitude_start,
                )

        tow_cost, rental_cost, instruction_cost, total_cost = (
            _member_flight_charge_breakdown(flight, member)
        )
        if total_cost <= Decimal("0.00"):
            continue
        flight_rows.append(
            {
                "flight": flight,
                "flight_date": flight.logsheet.log_date,
                "glider": flight.glider,
                "tow_cost": tow_cost,
                "rental_cost": rental_cost,
                "instruction_cost": instruction_cost,
                "total_cost": total_cost,
            }
        )

    misc_charges = list(
        MemberCharge.objects.filter(member=member, date__gte=start_date)
        .select_related("chargeable_item")
        .order_by("-date", "-created_at")
    )

    return flight_rows, misc_charges


def _link_commercial_ticket_to_flight(*, flight, ticket_number):
    """Attach commercial ticket to flight, redeeming only once flight is launched.

    Raises:
        ValidationError: If no ticket has that number, or the ticket is
            refunded, belongs to a different flight, or is redeemed with no
            flight because the flight it was redeemed on was deleted.
    """
    ticket = (
        CommercialTicket.objects.select_for_update()
        .filter(ticket_number=ticket_number)
        .first()
    )
    if not ticket:
        raise ValidationError("Ticket number does not exist.")

    if ticket.status == CommercialTicket.Status.REFUNDED:
        raise ValidationError("Refunded tickets cannot be used for flights.")

    if ticket.status == CommercialTicket.Status.REDEEMED and ticket.flight_id is None:
        raise ValidationError(CommercialTicket.REDEEMED_FLIGHT_DELETED_MESSAGE)

    if ticket.flight_id not in {None, flight.pk}:
        if ticket.status == CommercialTicket.Status.REDEEMED:
            raise ValidationError("Ticket is already redeemed by a different flight.")
        raise ValidationError(
            "Ticket is already reserved by a different pending flight."
        )

    if ticket.status == CommercialTicket.Status.AVAILABLE:
        if flight.launch_time is None:
            if ticket.flight_id is None:
                ticket.flight = flight
                ticket.save()
        else:
            ticket.transition_to(CommercialTicket.Status.REDEEMED, flight=flight)

    CommercialRide.objects.update_or_create(
        flight=flight,
        defaults={
            "ticket": ticket,
            "commercial_pilot": flight.pilot,
            "revenue_amount": ticket.amount_paid,
        },
    )


def _release_pending_ticket_assignment(*, ticket, flight):
    """Release a pending ticket soft-lock from a flight when reassigned/removed."""
    if not ticket:
        return
    if ticket.status != CommercialTicket.Status.AVAILABLE:
        return
    if flight.launch_time is not None:
        return
    if ticket.flight_id != flight.pk:
        return
    ticket.flight = None
    ticket.save(update_fields=["flight"])


@active_member_required
def tow_pilot_logbook(request):
    """Show the current member's tow activity summary for the last 365 days."""
    if not getattr(request.user, "towpilot", False):
        messages.error(request, "Only tow pilots can access the tow logbook.")
        return redirect("home")

    start_date = timezone.localdate() - timedelta(days=365)
    tow_logbook_data = get_tow_logbook_data(request.user, start_date)

    return render(
        request,
        "logsheet/tow_pilot_logbook.html",
        {
            **tow_logbook_data,
            "start_date": start_date,
            "estimated_tach_per_tow": TOW_LOGBOOK_ESTIMATED_TACH_PER_TOW,
            "estimated_hobbs_per_tow": TOW_LOGBOOK_ESTIMATED_HOBBS_PER_TOW,
        },
    )


@active_member_required
def tow_pilot_logbook_csv(request):
    """Export a tow pilot member's day-level tow logbook rows as CSV."""
    if not getattr(request.user, "towpilot", False):
        messages.error(request, "Only tow pilots can export the tow logbook.")
        return redirect("home")

    start_date = timezone.localdate() - timedelta(days=365)
    tow_logbook_data = get_tow_logbook_data(request.user, start_date)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="tow_logbook_{timezone.localdate().isoformat()}.csv"'
    )

    writer = csv.writer(response)
    writer.writerow(
        [
            "Date",
            "Airfield",
            "Your Tows",
            "Tow Hours (Tach)",
            "Hours Source",
        ]
    )

    for row in tow_logbook_data["day_rows"]:
        writer.writerow(
            [
                row["tow_date"].isoformat(),
                _sanitize_csv_cell(row["airfield_identifier"]),
                row["your_tows"],
                f"{row['tow_hours']:.2f}",
                row["hours_source"],
            ]
        )

    return response


@never_cache
@active_member_required
def stats_dump_export_queue(request):
    """Render queue page on GET and enqueue asynchronous export on POST."""
    if not has_stats_dump_export_access(request.user):
        return HttpResponseForbidden("You do not have permission to export stats dump.")

    if request.method == "GET":
        return render(request, "logsheet/stats_dump_export_start.html")

    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])

    outbox = StatsDumpOutbox.objects.create(
        requested_by=request.user,
        status=StatsDumpOutbox.STATUS_PENDING,
    )
    messages.info(
        request,
        "Stats dump queued. This can take a while for large datasets.",
    )
    return redirect("logsheet:stats_dump_export_status", pk=outbox.pk)


@never_cache
@active_member_required
def stats_dump_export_status(request, pk):
    """Display status for an asynchronous stats dump export job."""
    if not has_stats_dump_export_access(request.user):
        return HttpResponseForbidden("You do not have permission to export stats dump.")

    export_job = get_object_or_404(StatsDumpOutbox, pk=pk)
    if not request.user.is_superuser and export_job.requested_by_id != request.user.id:
        return HttpResponseForbidden("You do not have permission to view this export.")

    download_available = (
        export_job.status == StatsDumpOutbox.STATUS_READY
        and bool(export_job.result_file)
        and private_stats_name(export_job.result_file.name)
        and not stats_dump_expired(export_job)
    )
    return render(
        request,
        "logsheet/stats_dump_export_status.html",
        {
            "export_job": export_job,
            "download_available": download_available,
            "polling": export_job.status
            in [
                StatsDumpOutbox.STATUS_PENDING,
                StatsDumpOutbox.STATUS_PROCESSING,
            ],
        },
    )


@never_cache
@active_member_required
def stats_dump_export_download(request, pk):
    """Download a completed asynchronous stats dump export file."""
    if not has_stats_dump_export_access(request.user):
        return HttpResponseForbidden("You do not have permission to export stats dump.")

    export_job = get_object_or_404(StatsDumpOutbox, pk=pk)
    if not request.user.is_superuser and export_job.requested_by_id != request.user.id:
        return HttpResponseForbidden("You do not have permission to view this export.")

    if export_job.status == StatsDumpOutbox.STATUS_EXPIRED:
        return HttpResponseGone("Export expired or retired. Please queue a new export.")

    if export_job.status != StatsDumpOutbox.STATUS_READY or not export_job.result_file:
        messages.error(request, "Export file is not ready yet.")
        return redirect("logsheet:stats_dump_export_status", pk=export_job.pk)

    filename = export_job.result_filename or f"stats_dump_{export_job.pk}.csv"
    if not private_stats_name(export_job.result_file.name) or stats_dump_expired(
        export_job
    ):
        return HttpResponseGone("Export expired or retired. Please queue a new export.")
    try:
        exported_file = export_job.result_file.open("rb")
    except FileNotFoundError:
        return HttpResponseGone(
            "Export is no longer available. Please queue a new export."
        )
    return FileResponse(
        exported_file,
        as_attachment=True,
        filename=filename,
        content_type="text/csv",
    )


@active_member_required
def personal_charges_summary(request):
    """Show the authenticated member's ledger statement or recent operational charges."""
    site_config = SiteConfiguration.objects.first()
    billing_app_enabled = bool(site_config and site_config.billing_app_enabled)

    if billing_app_enabled:
        from billing.models import Ledger
        from billing.services import get_balance, get_statement_rows

        ledger = Ledger.objects.filter(member=request.user).first()

        return render(
            request,
            "logsheet/personal_charges_summary.html",
            {
                "billing_active": True,
                "statement_rows": list(reversed(get_statement_rows(ledger))),
                "ledger_balance": get_balance(ledger) if ledger else Decimal("0.00"),
            },
        )

    days = request.GET.get("days")
    try:
        days = int(days) if days is not None else 365
    except ValueError:
        days = 365
    days = max(1, min(days, 3650))
    start_date = timezone.localdate() - timedelta(days=days)

    flight_rows, misc_charges = _get_personal_charge_data(request.user, start_date)
    total_owed = sum(
        (row["total_cost"] for row in flight_rows),
        Decimal("0.00"),
    ) + sum((charge.total_price for charge in misc_charges), Decimal("0.00"))

    return render(
        request,
        "logsheet/personal_charges_summary.html",
        {
            "billing_active": False,
            "days": days,
            "start_date": start_date,
            "flight_rows": flight_rows,
            "misc_charges": misc_charges,
            "total_owed": total_owed,
        },
    )


@active_member_required
def personal_charges_summary_csv(request):
    """Export the authenticated member's charges as ledger or recent operational data."""
    site_config = SiteConfiguration.objects.first()
    billing_app_enabled = bool(site_config and site_config.billing_app_enabled)

    if billing_app_enabled:
        from billing.models import Ledger
        from billing.services import get_statement_rows

        ledger = Ledger.objects.filter(member=request.user).first()

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="personal_charges_{timezone.localdate().isoformat()}.csv"'
        )

        writer = csv.writer(response)
        writer.writerow(["Date", "Type", "Description", "Debit", "Credit", "Balance"])
        for row in get_statement_rows(ledger):
            entry = row["entry"]
            writer.writerow(
                [
                    entry.effective_date.isoformat(),
                    _sanitize_csv_cell(entry.get_kind_display()),
                    _sanitize_csv_cell(entry.member_description),
                    f"{entry.amount:.2f}" if entry.effect == "debit" else "",
                    f"{entry.amount:.2f}" if entry.effect == "credit" else "",
                    f"{row['running_balance']:.2f}",
                ]
            )

        return response

    days = request.GET.get("days")
    try:
        days = int(days) if days is not None else 365
    except ValueError:
        days = 365
    days = max(1, min(days, 3650))
    start_date = timezone.localdate() - timedelta(days=days)

    flight_rows, misc_charges = _get_personal_charge_data(request.user, start_date)
    combined_rows = []
    for row in flight_rows:
        flight = row["flight"]
        combined_rows.append(
            {
                "date": row["flight_date"],
                "type": "Flight",
                "description": _sanitize_csv_cell(
                    f"{flight.glider} — tow/rental/instruction"
                ),
                "amount": row["total_cost"],
            }
        )
    for charge in misc_charges:
        combined_rows.append(
            {
                "date": charge.date,
                "type": _sanitize_csv_cell(charge.chargeable_item.name),
                "description": _sanitize_csv_cell(
                    charge.notes or charge.chargeable_item.name
                ),
                "amount": charge.total_price,
            }
        )
    combined_rows.sort(key=lambda row: row["date"], reverse=True)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="personal_charges_{timezone.localdate().isoformat()}.csv"'
    )

    writer = csv.writer(response)
    writer.writerow(["Date", "Type", "Description", "Debit", "Credit", "Balance"])
    for row in combined_rows:
        writer.writerow(
            [
                row["date"].isoformat(),
                row["type"],
                row["description"],
                f"{row['amount']:.2f}",
                "",
                "",
            ]
        )

    return response


@active_member_required
def export_logsheet_finances_csv(request, pk):
    """Export finalized per-flight charges for active members, as before."""
    logsheet = get_object_or_404(Logsheet, pk=pk)

    if not logsheet.finalized:
        messages.error(
            request,
            "This CSV is available only after the logsheet is finalized.",
        )
        return redirect("logsheet:manage_logsheet_finances", pk=logsheet.pk)

    flights = list(
        logsheet.flights.select_related(
            "pilot",
            "split_with",
            "glider",
            "towplane",
        )
        .exclude(commercial_ride=True)
        .order_by("launch_time", "pk")
    )

    # Avoid per-flight SiteConfiguration lookups when legacy finalized flights
    # rely on calculated properties (retrieve waiver checks).
    site_config = SiteConfiguration.objects.first()
    for flight in flights:
        flight._site_config_cache = site_config

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="Flights_{logsheet.log_date.isoformat()}.csv"'
    )

    writer = csv.writer(response)
    writer.writerow(
        [
            "Inv Num",
            "Customer",
            "Invoice Date",
            "Service Date",
            "Product/Service",
            "Quantity",
            "Rate",
            "Amount",
        ]
    )

    # Treasurer compatibility: allocate invoice numbers from a high 5-digit
    # namespace and offset by logsheet PK to avoid collisions across exports.
    base_invoice_num = 90000 + (int(logsheet.pk or 0) * 1000)
    next_invoice_num = base_invoice_num
    member_invoice_numbers = {}

    for flight in flights:
        tow_base = (
            flight.tow_cost_actual
            if flight.tow_cost_actual is not None
            else (flight.tow_cost_calculated or Decimal("0.00"))
        )
        rental_base = _effective_rental_cost(flight) or Decimal("0.00")
        instruction_base = flight.instruction_fee_actual or Decimal("0.00")

        allocations = split_flight_costs(
            flight.pilot,
            flight.split_with,
            flight.split_type,
            tow_base,
            rental_base,
            instruction_base,
        )

        member_allocations = [
            (member, split_values)
            for member, split_values in allocations.items()
            if member
        ]
        for member, split_values in member_allocations:
            if member.pk not in member_invoice_numbers:
                member_invoice_numbers[member.pk] = str(next_invoice_num)
                next_invoice_num += 1
            invoice_num = member_invoice_numbers[member.pk]

            customer_name = _sanitize_csv_cell(_csv_customer_name(member))
            invoice_date = logsheet.log_date.isoformat()
            service_date = logsheet.log_date.isoformat()

            rental_amount = quantize_currency(split_values.get("rental"))
            if rental_amount > Decimal("0.00"):
                duration = flight.computed_duration
                if duration and duration.total_seconds() > 0:
                    qty_minutes = Decimal(str(duration.total_seconds())) / Decimal("60")
                    quantity = qty_minutes.quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                else:
                    quantity = Decimal("1")

                rate = (
                    (rental_amount / quantity).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    if quantity > 0
                    else rental_amount
                )
                glider_name = _csv_glider_product_name(flight.glider)

                writer.writerow(
                    [
                        invoice_num,
                        customer_name,
                        invoice_date,
                        service_date,
                        f"{glider_name} Rental",
                        _format_charge_csv_number(quantity),
                        _format_charge_csv_number(rate),
                        _format_charge_csv_number(rental_amount),
                    ]
                )

            tow_amount = quantize_currency(split_values.get("tow"))
            if tow_amount > Decimal("0.00"):
                towplane_name = _csv_towplane_product_name(flight.towplane)
                towplane_token = "".join(str(towplane_name).split())
                tow_height_token = (
                    str(flight.release_altitude)
                    if flight.release_altitude is not None
                    else ""
                )
                tow_product_service = _sanitize_csv_cell(
                    f"{tow_height_token}{towplane_token}Tow"
                )

                writer.writerow(
                    [
                        invoice_num,
                        customer_name,
                        invoice_date,
                        service_date,
                        tow_product_service,
                        "1",
                        _format_charge_csv_number(tow_amount),
                        _format_charge_csv_number(tow_amount),
                    ]
                )

            instruction_amount = quantize_currency(split_values.get("instruction"))
            if instruction_amount > Decimal("0.00"):
                writer.writerow(
                    [
                        invoice_num,
                        customer_name,
                        invoice_date,
                        service_date,
                        "Instruction Fee",
                        "1",
                        _format_charge_csv_number(instruction_amount),
                        _format_charge_csv_number(instruction_amount),
                    ]
                )

    return response


def get_validation_message(validation_error):
    """
    Extract user-facing message from a Django ValidationError.

    This helper ensures we only expose the message text, not any
    internal exception details. ValidationError messages are designed
    to be shown to users (e.g., "This glider is already scheduled...").

    Args:
        validation_error: Django ValidationError instance

    Returns:
        str: The user-facing error message
    """
    # Access .messages directly - Django ValidationError always has this
    if hasattr(validation_error, "messages") and validation_error.messages:
        return "; ".join(str(m) for m in validation_error.messages)
    # Fallback: generic message instead of str(exception) to avoid stack trace exposure
    return "Validation failed"


@require_POST
@active_member_required
def update_flight_split(request, flight_id):
    flight = get_object_or_404(Flight, id=flight_id)
    logsheet = flight.logsheet
    reason = ""
    if logsheet.finalized:
        if not (
            request.user.is_superuser
            or has_logsheet_finance_access(request.user)
            or request.user == flight.pilot
        ):
            return JsonResponse(
                {
                    "success": False,
                    "error": "Only the pilot or a treasurer can request a finalized split.",
                },
                status=403,
            )
        reason = (request.POST.get("reason") or "").strip()
        if not reason:
            return JsonResponse(
                {"success": False, "error": "A correction reason is required."},
                status=400,
            )

    split_with_id = request.POST.get("split_with")
    split_type = request.POST.get("split_type")

    # Allow clearing the split by accepting empty values. If provided, validate.
    split_with = None
    if split_with_id:
        try:
            split_with = Member.objects.get(id=split_with_id)
        except Member.DoesNotExist:
            return JsonResponse(
                {"success": False, "error": "Invalid member selected."}, status=400
            )

    # Validate split_type only if provided (non-empty). Empty => clear.
    valid_types = ["even", "tow", "rental", "full"]
    split_type_value = split_type or None
    if split_type_value and split_type_value not in valid_types:
        return JsonResponse(
            {"success": False, "error": "Invalid split type."}, status=400
        )

    if logsheet.finalized and (not split_with or not split_type_value):
        return JsonResponse(
            {
                "success": False,
                "error": "Finalized corrections require a shared-flight split.",
            },
            status=400,
        )

    if logsheet.finalized:
        from billing.models import FlightChargeSnapshot
        from billing.periods import is_period_closed, lock_period_for_date

        if split_with == request.user:
            return JsonResponse(
                {
                    "success": False,
                    "error": "You cannot request a split with yourself.",
                },
                status=400,
            )
        if is_period_closed(logsheet.log_date):
            return JsonResponse(
                {
                    "success": False,
                    "error": "This flight's billing period is closed. Contact a treasurer for a correction.",
                },
                status=400,
            )

        current_version = (
            FlightChargeSnapshot.objects.filter(flight=flight)
            .order_by("-allocation_version")
            .values_list("allocation_version", flat=True)
            .first()
        )
        if current_version is None:
            return JsonResponse(
                {
                    "success": False,
                    "error": "The flight has no posted billing allocation.",
                },
                status=400,
            )

        if not split_with or not split_type_value:
            return JsonResponse(
                {"success": False, "error": "A split partner and type are required."},
                status=400,
            )

        with transaction.atomic():
            if lock_period_for_date(logsheet.log_date):
                return JsonResponse(
                    {
                        "success": False,
                        "error": "This flight's billing period is closed. Contact a treasurer for a correction.",
                    },
                    status=400,
                )
            FlightSplitRequest.objects.filter(
                flight=flight, status=FlightSplitRequest.Status.PENDING
            ).update(
                status=FlightSplitRequest.Status.CANCELLED,
                resolved_at=timezone.now(),
            )
            split_request = FlightSplitRequest.objects.create(
                flight=flight,
                requester=request.user,
                requested_member=split_with,
                split_type=split_type_value,
                reason=reason,
                allocation_version=current_version,
                expires_at=timezone.now() + timedelta(days=7),
            )

            queue_split_email(split_request)
        request_url = reverse(
            "logsheet:flight_split_request_detail", args=[split_request.token]
        )
        return JsonResponse(
            {
                "success": True,
                "request_pending": True,
                "request_id": split_request.pk,
                "request_url": request_url,
            }
        )

    flight.split_with = split_with
    flight.split_type = split_type_value
    flight.save(update_fields=["split_with", "split_type"])
    return JsonResponse({"success": True})


@active_member_required
def flight_split_request_list(request):
    if not has_logsheet_finance_access(request.user):
        return HttpResponseForbidden("Treasurer access is required.")
    now = timezone.now()
    FlightSplitRequest.objects.filter(
        status__in=(
            FlightSplitRequest.Status.PENDING,
            FlightSplitRequest.Status.LOCKED,
        ),
        expires_at__lte=now,
    ).update(status=FlightSplitRequest.Status.EXPIRED, resolved_at=now)
    requests = FlightSplitRequest.objects.filter(
        status__in=(
            FlightSplitRequest.Status.PENDING,
            FlightSplitRequest.Status.LOCKED,
        )
    ).select_related("flight", "requester", "requested_member")
    return render(
        request, "logsheet/flight_split_request_list.html", {"requests": requests}
    )


@active_member_required
def flight_split_request_detail(request, token):
    from billing.ledger_services import lock_books
    from billing.periods import (
        can_member_resolve_split_request,
        is_period_closed,
        lock_period_for_date,
    )

    split_request = get_object_or_404(
        FlightSplitRequest.objects.select_related(
            "flight", "requester", "requested_member"
        ),
        token=token,
    )
    if request.user not in {
        split_request.requester,
        split_request.requested_member,
    } and not has_logsheet_finance_access(request.user):
        return HttpResponseForbidden("You cannot view this split request.")

    period_closed = is_period_closed(split_request.flight.logsheet.log_date)
    can_member_resolve = can_member_resolve_split_request(split_request)
    is_treasurer = has_logsheet_finance_access(request.user)
    treasurer_can_act = is_treasurer and (
        split_request.status
        in (FlightSplitRequest.Status.PENDING, FlightSplitRequest.Status.LOCKED)
    )
    if request.method == "GET":
        return render(
            request,
            "logsheet/flight_split_request_detail.html",
            {
                "split_request": split_request,
                "period_closed": period_closed,
                "can_member_resolve": can_member_resolve,
                "is_treasurer": is_treasurer,
                "treasurer_can_act": treasurer_can_act,
            },
        )
    if request.method != "POST":
        return HttpResponseNotAllowed(["GET", "POST"])
    if (
        request.user == split_request.requester
        and request.POST.get("decision") == "cancel"
    ):
        with transaction.atomic():
            split_request = FlightSplitRequest.objects.select_for_update().get(
                pk=split_request.pk
            )
            if split_request.status == FlightSplitRequest.Status.PENDING:
                split_request.status = FlightSplitRequest.Status.CANCELLED
                split_request.resolved_at = timezone.now()
                split_request.save(update_fields=["status", "resolved_at"])
                messages.info(request, "The flight split request was cancelled.")
        return redirect(
            "logsheet:flight_split_request_detail", token=split_request.token
        )
    treasurer_override = is_treasurer
    if request.user != split_request.requested_member and not treasurer_override:
        return HttpResponseForbidden("Only the requested member can decide this split.")
    decision = request.POST.get("decision")
    if decision not in {"accept", "reject"}:
        messages.error(request, "Invalid decision. Choose accept or reject.")
        return redirect(
            "logsheet:flight_split_request_detail", token=split_request.token
        )
    treasurer_reason = request.POST.get("treasurer_reason", "").strip()
    if treasurer_override and not treasurer_reason:
        messages.error(request, "A treasurer override reason is required.")
        return redirect(
            "logsheet:flight_split_request_detail", token=split_request.token
        )

    log_date = split_request.flight.logsheet.log_date
    with transaction.atomic():
        # Books lock first, like every other club-books write, so a posting
        # holding it can't deadlock with this one over the period lock.
        lock_books()
        # Lock the billing period before the split request: close_period()
        # takes the same two locks in that order, so the two can't deadlock.
        period_closed = lock_period_for_date(log_date)
        split_request = (
            FlightSplitRequest.objects.select_for_update()
            .select_related("flight")
            .get(pk=split_request.pk)
        )
        allowed_statuses = {FlightSplitRequest.Status.PENDING}
        if is_treasurer:
            allowed_statuses.add(FlightSplitRequest.Status.LOCKED)
        if split_request.status not in allowed_statuses:
            messages.error(request, "This split request has already been resolved.")
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )
        can_member_resolve = can_member_resolve_split_request(split_request)
        if period_closed and not treasurer_override and not can_member_resolve:
            messages.error(
                request, "This billing period is closed. Contact a treasurer."
            )
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )
        if split_request.expires_at <= timezone.now():
            split_request.status = FlightSplitRequest.Status.EXPIRED
            split_request.resolved_at = timezone.now()
            split_request.save(update_fields=["status", "resolved_at"])
            messages.error(request, "This split request has expired.")
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )
        if decision == "reject":
            split_request.status = FlightSplitRequest.Status.REJECTED
            split_request.resolved_at = timezone.now()
            if treasurer_override:
                split_request.resolution_reason = (
                    f"Treasurer override by {request.user}: {treasurer_reason}"
                )
            split_request.save(
                update_fields=["status", "resolved_at", "resolution_reason"]
            )
            queue_split_email(split_request)
            messages.info(
                request, "The flight split request was rejected. No charges changed."
            )
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )

        from billing.models import FlightChargeSnapshot
        from billing.services import correct_flight_charges
        from siteconfig.timezone_utils import get_club_today

        current_version = (
            FlightChargeSnapshot.objects.filter(flight=split_request.flight)
            .order_by("-allocation_version")
            .values_list("allocation_version", flat=True)
            .first()
        )
        if current_version is None:
            messages.error(
                request,
                "The flight has no posted billing allocation; submit a new split request.",
            )
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )
        if current_version != split_request.allocation_version:
            split_request.status = FlightSplitRequest.Status.STALE
            split_request.resolved_at = timezone.now()
            split_request.save(update_fields=["status", "resolved_at"])
            queue_split_email(split_request)
            messages.error(
                request, "The flight charges changed; submit a new split request."
            )
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )

        flight = split_request.flight
        flight.split_with = split_request.requested_member
        flight.split_type = split_request.split_type
        allocations = get_billing_allocations(
            flight, allocation_version=split_request.allocation_version + 1
        )
        try:
            correct_flight_charges(
                flight=flight,
                actor=request.user,
                allocations=allocations,
                effective_date=get_club_today(),
                reason=(
                    f"Treasurer override by {request.user}: {treasurer_reason}; "
                    if treasurer_override
                    else ""
                )
                + f"Approved split request #{split_request.pk}: {split_request.reason}",
            )
        except ValidationError as exc:
            messages.error(request, get_validation_message(exc))
            return redirect(
                "logsheet:flight_split_request_detail", token=split_request.token
            )
        flight.save(update_fields=["split_with", "split_type"])
        split_request.status = FlightSplitRequest.Status.ACCEPTED
        split_request.resolved_at = timezone.now()
        if treasurer_override:
            split_request.resolution_reason = (
                f"Treasurer override by {request.user}: {treasurer_reason}"
            )
        split_request.save(update_fields=["status", "resolved_at", "resolution_reason"])

        queue_split_email(split_request)
    messages.success(
        request, "The split was approved and the flight charges were corrected."
    )
    return redirect("logsheet:flight_split_request_detail", token=split_request.token)


# --- LANDING NOW AJAX ENDPOINT ---


@require_POST
@active_member_required
def land_flight_now(request, flight_id):
    import json

    from django.core.exceptions import ValidationError

    from .forms import validate_glider_availability

    try:
        flight = get_object_or_404(Flight, pk=flight_id)
        if not flight.launch_time:
            return JsonResponse(
                {"success": False, "error": "Flight has not launched yet."}, status=400
            )
        if flight.landing_time:
            return JsonResponse(
                {"success": False, "error": "Flight already landed."}, status=400
            )
        data = json.loads(request.body.decode())
        landing_time_str = data.get("landing_time")
        if not landing_time_str:
            return JsonResponse(
                {"success": False, "error": "No landing time provided."}, status=400
            )
        landing_time = parse_time(landing_time_str)
        if not landing_time:
            return JsonResponse(
                {"success": False, "error": "Invalid time format."}, status=400
            )

        # Validate glider availability before setting landing time
        try:
            validate_glider_availability(
                flight, flight.glider, flight.launch_time, landing_time
            )
        except ValidationError as e:
            # Use helper to extract only user-facing message (not stack trace)
            return JsonResponse(
                {"success": False, "error": get_validation_message(e)}, status=400
            )

        flight.landing_time = landing_time
        # Persist duration alongside landing_time because Flight.save() computes
        # duration and update_fields would otherwise drop that write.
        flight.save(update_fields=["landing_time", "duration"])
        return JsonResponse({"success": True})
    except Exception as e:
        logger.exception("Error landing flight %s", flight_id)
        return JsonResponse(
            {"success": False, "error": "An unexpected error occurred."},
            status=500,
        )


@require_POST
@active_member_required
def launch_flight_now(request, flight_id):
    import json

    from .forms import validate_glider_availability

    try:
        flight = get_object_or_404(Flight, pk=flight_id)
        if flight.launch_time:
            return JsonResponse(
                {"success": False, "error": "Flight already launched."}, status=400
            )
        data = json.loads(request.body.decode())
        launch_time_str = data.get("launch_time")
        if not launch_time_str:
            return JsonResponse(
                {"success": False, "error": "No launch time provided."}, status=400
            )
        launch_time = parse_time(launch_time_str)
        if not launch_time:
            return JsonResponse(
                {"success": False, "error": "Invalid time format."}, status=400
            )

        # Validate glider availability before setting launch time
        try:
            validate_glider_availability(
                flight, flight.glider, launch_time, flight.landing_time
            )
        except ValidationError as e:
            # Use helper to extract only user-facing message (not stack trace)
            return JsonResponse(
                {"success": False, "error": get_validation_message(e)}, status=400
            )

        try:
            with transaction.atomic():
                locked_flight = Flight.objects.select_for_update().get(pk=flight.pk)
                if locked_flight.launch_time:
                    return JsonResponse(
                        {"success": False, "error": "Flight already launched."},
                        status=400,
                    )

                locked_flight.launch_time = launch_time
                # Persist duration reset/compute together with launch_time updates.
                locked_flight.save(update_fields=["launch_time", "duration"])

                if locked_flight.commercial_ride:
                    try:
                        existing_ride = locked_flight.commercial_ride_record
                    except CommercialRide.DoesNotExist:
                        existing_ride = None
                    if existing_ride:
                        _link_commercial_ticket_to_flight(
                            flight=locked_flight,
                            ticket_number=existing_ride.ticket.ticket_number,
                        )
        except ValidationError as e:
            return JsonResponse(
                {"success": False, "error": get_validation_message(e)},
                status=400,
            )

        return JsonResponse({"success": True})
    except Exception as e:
        logger.exception("Error launching flight %s", flight_id)
        return JsonResponse(
            {"success": False, "error": "An unexpected error occurred."},
            status=500,
        )


# Delete logsheet if empty (no flights, no closeout, no payments)


@require_POST
@active_member_required
def delete_logsheet(request, pk):
    logsheet = get_object_or_404(Logsheet, pk=pk)
    has_towplane_closeout = (
        logsheet.towplane_closeouts.exists()
        if hasattr(logsheet, "towplane_closeouts")
        else False
    )
    if (
        logsheet.flights.count() == 0
        and not hasattr(logsheet, "closeout")
        and logsheet.payments.count() == 0
        and not logsheet.finalized
        and not has_towplane_closeout
    ):
        logsheet.delete()
        messages.success(request, "Logsheet deleted.")
        return redirect("logsheet:index")
    else:
        return HttpResponseForbidden(
            "Logsheet cannot be deleted: it has flights, closeout, payments, towplane summary, or is finalized."
        )


# AJAX API endpoint for duty assignment lookup


@require_GET
@active_member_required
def api_duty_assignment(request):
    from duty_roster.models import DutyAssignment

    date_str = request.GET.get("date")
    result = {
        "duty_officer": None,
        "assistant_duty_officer": None,
        "duty_instructor": None,
        "surge_instructor": None,
        "tow_pilot": None,
        "surge_tow_pilot": None,
    }
    if date_str:
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d").date()
            assignment = DutyAssignment.objects.filter(date=dt).first()
            if assignment:
                result["duty_officer"] = assignment.duty_officer_id
                result["assistant_duty_officer"] = assignment.assistant_duty_officer_id
                result["duty_instructor"] = assignment.instructor_id
                result["surge_instructor"] = assignment.surge_instructor_id
                result["tow_pilot"] = assignment.tow_pilot_id
                result["surge_tow_pilot"] = assignment.surge_tow_pilot_id
        except Exception as e:
            logging.warning(f"Failed to fetch duty assignments for date: {e}")
    return JsonResponse(result)


@require_GET
@active_member_required
def api_towplane_start_tach(request):
    towplane_id = request.GET.get("towplane_id")
    before_date = request.GET.get("before_date")

    if not towplane_id:
        return JsonResponse({"start_tach": None})

    try:
        towplane = Towplane.objects.get(pk=towplane_id)
    except (Towplane.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"start_tach": None})

    parsed_before_date = None
    if before_date:
        try:
            parsed_before_date = datetime.strptime(before_date, "%Y-%m-%d").date()
        except ValueError:
            return JsonResponse({"start_tach": None}, status=400)

    last_end = LogsheetTowplane.get_last_end_tach(
        towplane,
        before_date=parsed_before_date,
    )

    return JsonResponse(
        {"start_tach": f"{last_end:.2f}" if last_end is not None else None}
    )


#################################################
# index
# This function might have been abandoned.  Considering updating it or deleting it.
@active_member_required
def index(request):
    return render(request, "logsheet/index.html")


#################################################
# Handles the creation of a new logsheet.
#
# This view is accessible only to active members due to the `@active_member_required` decorator.
# It processes both GET and POST requests:
# - For GET requests, it initializes an empty `CreateLogsheetForm` and renders the logsheet creation page.
# - For POST requests, it validates the submitted form data, creates a new logsheet instance, associates it with the currently logged-in user, and saves it to the database. If successful, it redirects the user to the logsheet management page and displays a success message.
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#
# Returns:
#    HttpResponse: Renders the logsheet creation page with the form for GET requests.
#    HttpResponseRedirect: Redirects to the logsheet management page upon successful creation of a logsheet.


@active_member_required
def create_logsheet(request):
    if request.method == "POST":
        form = CreateLogsheetForm(request.POST)
        formset = LogsheetTowplaneFormSet(
            request.POST,
            queryset=LogsheetTowplane.objects.none(),
            prefix="towplanes",
        )
        if form.is_valid() and formset.is_valid():
            logsheet = form.save(commit=False)
            logsheet.created_by = request.user
            logsheet.save()
            # Attach the day-level towplane roster.
            for fs in formset.cleaned_data:
                if not fs or fs.get("DELETE"):
                    continue
                tp = fs.get("towplane")
                if not tp:
                    continue
                LogsheetTowplane.objects.update_or_create(
                    logsheet=logsheet,
                    towplane=tp,
                    defaults={
                        "tow_pilot": fs.get("tow_pilot"),
                        "start_tach": fs.get("start_tach"),
                    },
                )
            messages.success(
                request,
                f"Logsheet for {logsheet.log_date} at {logsheet.airfield} created.",
            )
            return redirect("logsheet:manage", pk=logsheet.pk)
    else:
        # Auto-populate duty crew for today's date
        form = CreateLogsheetForm(duty_assignment_date=date.today())
        # Pre-seed one empty towplane row so the formset is usable.
        # If a duty roster exists for today and includes a tow pilot, we
        # surface a single empty row; the operator can add more as needed.
        formset = LogsheetTowplaneFormSet(
            queryset=LogsheetTowplane.objects.none(),
            prefix="towplanes",
        )

    # Build a {towplane_id: last_end_tach} map so the client can pre-fill
    # the start_tach field as soon as a towplane is picked. Only includes
    # active, non-virtual towplanes.
    selected_log_date = date.today()
    log_date_value = form["log_date"].value()
    if log_date_value:
        try:
            selected_log_date = datetime.strptime(
                str(log_date_value), "%Y-%m-%d"
            ).date()
        except (TypeError, ValueError):
            selected_log_date = date.today()

    towplanes_for_prefill = Towplane.objects.filter(is_active=True)
    for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
        towplanes_for_prefill = towplanes_for_prefill.exclude(
            n_number__iexact=virtual_n_number
        )
    towplane_start_tach_map = {
        str(towplane_id): f"{last_end:.2f}"
        for towplane_id, last_end in LogsheetTowplane.get_last_end_tach_map(
            towplanes_for_prefill,
            before_date=selected_log_date,
        ).items()
        if last_end is not None
    }

    return render(
        request,
        "logsheet/start_logsheet.html",
        {
            "form": form,
            "towplane_formset": formset,
            "towplane_start_tach_map": towplane_start_tach_map,
        },
    )


#################################################
# manage_logsheet

# This view handles the management of a specific logsheet.
#
# It allows active members to:
# - View all flights associated with the logsheet, with optional filtering by pilot or instructor name.
# - Add new flights to the logsheet (if not finalized).
# - Finalize the logsheet, locking in all calculated costs as actual costs.
# - Reopen a finalized logsheet for revision (authorized users only).
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#    pk (int): The primary key of the logsheet to manage.
#
# Returns:
#    HttpResponse: Renders the logsheet management page with the list of flights and a form for adding flights.
#    HttpResponseRedirect: Redirects to the same page after performing actions like finalizing, revising, or adding flights.


@ensure_csrf_cookie
@active_member_required
def manage_logsheet(request, pk):
    logsheet = get_object_or_404(Logsheet, pk=pk)
    # Base queryset for all flights in the logsheet
    all_flights = (
        Flight.objects.select_related(
            "pilot",
            "instructor",
            "passenger",
            "glider",
            "towplane",
            "tow_pilot",
            "commercial_ride_record__ticket",
        )
        .filter(logsheet=logsheet)
        .order_by("-landing_time", "-launch_time")
    )

    # Filtered queryset for display purposes only
    flights = all_flights
    query = request.GET.get("q")
    if query:
        flights = flights.filter(
            Q(pilot__first_name__icontains=query)
            | Q(pilot__last_name__icontains=query)
            | Q(instructor__first_name__icontains=query)
            | Q(instructor__last_name__icontains=query)
        )

    if request.method == "POST" and "finalize" in request.POST:
        if logsheet.finalized:
            messages.info(request, "This logsheet has already been finalized.")
            return redirect("logsheet:manage", pk=logsheet.pk)

        # 🔒 REQUIRE CLOSEOUT BEFORE FINALIZATION
        if not hasattr(logsheet, "closeout"):
            messages.error(request, "Cannot finalize. Closeout has not been completed.")
            return redirect("logsheet:manage", pk=logsheet.pk)

        responsible_members = set()
        invalid_flights = []

        # Use unfiltered queryset for validation to avoid filtered subset issues
        for flight in all_flights:
            pilot = flight.pilot
            partner = flight.split_with
            split = flight.split_type

            # Ensure that the flight has a valid pilot
            if not flight.commercial_ride:
                if partner and split == "full":
                    responsible_members.add(partner)
                elif partner and split in ("even", "tow", "rental"):
                    responsible_members.update([pilot, partner])
                elif pilot:
                    responsible_members.add(pilot)

            # Validate required fields before finalization
            if flight.landing_time is None:
                invalid_flights.append(
                    f"Flight #{flight.id} is missing a landing time."
                )
            if flight.release_altitude is None:
                invalid_flights.append(
                    f"Flight #{flight.id} is missing a release altitude."
                )
            # Only require towplane and tow pilot for towplane launches
            if flight.requires_tow:
                if not flight.towplane:
                    invalid_flights.append(
                        f"Flight #{flight.id} is missing a tow plane."
                    )
                if not flight.tow_pilot:
                    invalid_flights.append(
                        f"Flight #{flight.id} is missing a tow pilot."
                    )
            if flight.launch_time is None:
                invalid_flights.append(f"Flight #{flight.id} is missing a launch time.")

        # Enforce required duty crew before finalization.
        # Tow pilot is a hard requirement (only when there are towplane launches).
        # Duty officer and instructor are optional (soft warning) — see Issue #1044:
        # clubs have ad-hoc days with no formal duty officer and days with no
        # instructor present, but still need a logsheet designated for the day.
        virtual_towplane_filter = (
            Q(towplane__n_number__iexact="SELF")
            | Q(towplane__n_number__iexact="WINCH")
            | Q(towplane__n_number__iexact="OTHER")
        )
        has_tow_flights = (
            all_flights.filter(
                launch_method=Flight.LaunchMethod.TOWPLANE,
            )
            .filter(Q(towplane__isnull=True) | ~virtual_towplane_filter)
            .exists()
        )

        site_config = SiteConfiguration.objects.first()
        duty_officer_title = (
            site_config.duty_officer_title if site_config else None
        ) or "Duty Officer"
        instructor_title = (
            site_config.instructor_title if site_config else None
        ) or "Instructor"
        towpilot_title = (
            site_config.towpilot_title if site_config else None
        ) or "Tow Pilot"

        # HARD BLOCK: tow pilot is required when any flight uses a towplane launch
        if has_tow_flights and not logsheet.tow_pilot:
            messages.error(
                request,
                f"Cannot finalize. Missing duty crew: {towpilot_title}.",
            )
            return redirect("logsheet:manage", pk=logsheet.pk)

        # SOFT WARNING: duty officer and instructor are optional; finalize proceeds
        missing_soft_roles = [
            label
            for label, value in [
                (duty_officer_title, logsheet.duty_officer),
                (instructor_title, logsheet.duty_instructor),
            ]
            if not value
        ]
        if missing_soft_roles:
            missing_roles_text = " / ".join(missing_soft_roles)
            verb = "was" if len(missing_soft_roles) == 1 else "were"
            messages.warning(
                request,
                f"Heads up: no {missing_roles_text} {verb} recorded for this "
                "logsheet. Missing duty crew will not by itself prevent "
                "finalization; other validation checks still apply.",
            )

        missing = []

        # Check if all responsible members have a payment method set
        for member in responsible_members:
            try:
                payment = LogsheetPayment.objects.get(logsheet=logsheet, member=member)
                if not payment.payment_method:
                    missing.append(member)
            except LogsheetPayment.DoesNotExist:
                missing.append(member)

        # If there are invalid flights, do not finalize
        if invalid_flights:
            for msg in invalid_flights:
                messages.error(request, msg)
            return redirect("logsheet:manage", pk=logsheet.pk)

        # If there are missing payment methods, do not finalize
        if missing:
            messages.error(
                request,
                "Cannot finalize. Missing payment method for: "
                + ", ".join(str(m) for m in missing),
            )
            return redirect("logsheet:manage_logsheet_finances", pk=logsheet.pk)

        # Check towplane closeout data if there were flights
        # Use unfiltered queryset for validation
        if all_flights.exists():
            from logsheet.utils.towplane_utils import (
                get_towplanes_requiring_closeout_data,
            )

            towplane_closeouts = logsheet.towplane_closeouts.all()
            missing_towplane_data = []

            # Only towplanes that actually flew on this logsheet or carry
            # rental charges require closeout data; orphan closeout/roster
            # rows must not block finalization (issue #1122)
            for towplane in get_towplanes_requiring_closeout_data(logsheet):
                closeout = towplane_closeouts.filter(towplane=towplane).first()

                if not closeout:
                    missing_towplane_data.append(
                        f"Missing closeout data for {towplane.n_number}"
                    )
                elif (
                    closeout.start_tach is None or closeout.end_tach is None
                ) and closeout.fuel_added is None:
                    missing_towplane_data.append(
                        f"Missing tach times or fuel data for {towplane.n_number}"
                    )

            if missing_towplane_data:
                for msg in missing_towplane_data:
                    messages.error(request, f"Cannot finalize. {msg}")
                return redirect("logsheet:manage", pk=logsheet.pk)

        # Perform the core finalization writes inside a single atomic
        # transaction so that flight saves, logsheet.finalized, and the
        # revision log entry either all succeed or all roll back together.
        # on_commit() is registered inside the block so the summary email,
        # and any post-finalization behavior outside this block, run after
        # the DB commit rather than inline.
        try:
            finalized = finalize_logsheet_financials(
                logsheet_id=logsheet.pk,
                actor=request.user,
                enqueue_summary=enqueue_finalization_summary_email_job,
            )
        except ValidationError as exc:
            # finalize_logsheet_financials is @transaction.atomic, so a
            # ValidationError raised inside it already rolls back its writes.
            # Surface the service's completeness failure as a user error
            # instead of a 500.
            messages.error(
                request,
                f"Cannot finalize. {get_validation_message(exc)}",
            )
            return redirect("logsheet:manage", pk=logsheet.pk)

        if not finalized:
            messages.info(request, "This logsheet has already been finalized.")
            return redirect("logsheet:manage", pk=logsheet.pk)

        # Retire visiting pilot token when logsheet is finalized
        config = SiteConfiguration.objects.first()
        if config and config.visiting_pilot_enabled and config.visiting_pilot_token:
            config.retire_visiting_pilot_token()
            logger.info(
                f"Retired visiting pilot token for finalized logsheet {logsheet.pk}"
            )
        elif config is None:
            logger.warning(
                f"SiteConfiguration row is missing. Could not retire visiting pilot token for finalized logsheet {logsheet.pk}."
            )

        messages.success(
            request, "Logsheet has been finalized and all costs locked in."
        )
        return redirect("logsheet:manage", pk=logsheet.pk)

    # If the logsheet is finalized, prevent adding new flights
    # This check is done here to ensure that only authorized users can reopen finalized logbooks
    # If there is a "revise", then we'll remove the finalized status
    # and the logsheet can be returned to editing status.
    elif request.method == "POST":
        if "revise" in request.POST:
            from billing.models import LedgerEntry
            from logsheet.utils.permissions import can_unfinalize_logsheet

            if LedgerEntry.objects.filter(
                flight__logsheet=logsheet,
                kind=LedgerEntry.Kind.FLIGHT_CHARGE,
            ).exists():
                messages.error(
                    request,
                    "This logsheet has posted billing entries and requires an audited billing correction.",
                )
                return redirect("logsheet:manage", pk=logsheet.pk)

            if can_unfinalize_logsheet(request.user, logsheet):
                logsheet.finalized = False
                logsheet.save()

                RevisionLog.objects.create(
                    logsheet=logsheet,
                    revised_by=request.user,
                    note="Logsheet returned to revised state",
                )

            else:
                treasurer_title = get_role_title("treasurer")
                return HttpResponseForbidden(
                    format_html(
                        "You do not have permission to unfinalize this logsheet. "
                        "Only superusers, members with the {} role, "
                        "webmasters, or the duty officer "
                        "who finalized it can unfinalize a logsheet.",
                        treasurer_title,
                    )
                )
            return redirect("logsheet:manage", pk=logsheet.pk)

    revisions = (
        RevisionLog.objects.select_related("revised_by")
        .filter(logsheet=logsheet)
        .order_by("-revised_at")
    )

    flight_total = flights.count()
    flight_landed = flights.filter(
        launch_time__isnull=False, landing_time__isnull=False
    ).count()
    flight_flying = flights.filter(
        launch_time__isnull=False, landing_time__isnull=True
    ).count()
    flight_pending = flights.filter(launch_time__isnull=True).count()

    from logsheet.utils.permissions import can_edit_logsheet

    # Get glider reservations for this day (Issue #410)
    reservations = GliderReservation.get_reservations_for_date(logsheet.log_date)

    context = {
        "logsheet": logsheet,
        "flights": flights,
        "can_edit": can_edit_logsheet(request.user, logsheet),
        "revisions": revisions,
        "flight_total": flight_total,
        "flight_landed": flight_landed,
        "flight_flying": flight_flying,
        "flight_pending": flight_pending,
        "reservations": reservations,
        # Issue #1155: closeout summary on the main logsheet view
        "towplane_closeouts": logsheet.towplane_closeouts.select_related(
            "towplane"
        ).order_by("towplane__name"),
        "maintenance_issues": logsheet.maintenance_issues.select_related(
            "reported_by", "glider", "towplane"
        ),
        "gliders": Glider.objects.filter(club_owned=True, is_active=True).order_by(
            "n_number"
        ),
        "towplanes": Towplane.objects.filter(is_active=True).order_by("n_number"),
        "oil_additions": OilAddition.objects.filter(date=logsheet.log_date)
        .select_related("towplane")
        .order_by("towplane__n_number", "pk"),
    }
    # Find previous logsheet
    previous_logsheet = (
        Logsheet.objects.filter(log_date__lt=logsheet.log_date)
        .order_by("-log_date")
        .first()
    )

    # Find next logsheet
    next_logsheet = (
        Logsheet.objects.filter(log_date__gt=logsheet.log_date)
        .order_by("log_date")
        .first()
    )

    # Add them to your context
    context["previous_logsheet"] = previous_logsheet
    context["next_logsheet"] = next_logsheet

    # Add visiting pilot configuration with daily token
    config = SiteConfiguration.objects.first()
    if config and config.visiting_pilot_enabled:
        config.visiting_pilot_daily_token = config.get_or_create_daily_token()
    context["visiting_pilot_config"] = config
    context["commercial_rides_enabled"] = bool(
        config and config.commercial_rides_enabled
    )
    context["towplane_pilot_map"] = {
        str(row.towplane_id): {
            "pilot_id": row.tow_pilot_id,
            "pilot_name": row.tow_pilot.full_display_name if row.tow_pilot else None,
        }
        for row in logsheet.scheduled_towplanes.select_related("towplane", "tow_pilot")
    }

    return render(request, "logsheet/logsheet_manage.html", context)


#################################################
# view_flight
# This view handles the viewing of a specific flight within a logsheet.


@active_member_required
def view_flight(request, pk):
    flight = get_object_or_404(Flight, pk=pk)
    rental_cost_effective = _effective_rental_cost(flight)
    is_modal = request.headers.get("HX-Request") == "true"
    if is_modal:
        return render(
            request,
            "logsheet/flight_detail_content.html",
            {
                "flight": flight,
                "is_modal": True,
                "rental_cost_effective": rental_cost_effective,
            },
        )
    return render(
        request,
        "logsheet/flight_view.html",
        {
            "flight": flight,
            "is_modal": False,
            "rental_cost_effective": rental_cost_effective,
        },
    )


#################################################
# list_logsheets

# This view handles the listing of all logsheets.
#
# It allows active members to:
# - View a list of all logsheets, optionally filtered by a search query.
# - Search logsheets by log date, location, or the username of the creator.
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#
# Returns:
#    HttpResponse: Renders the logsheet list page with the filtered or unfiltered list of logsheets.


@active_member_required
def list_logsheets(request):
    query = request.GET.get("q", "")
    # Default to current year
    year = request.GET.get("year", str(timezone.now().year))
    logsheets = Logsheet.objects.all()

    if year:
        logsheets = logsheets.filter(log_date__year=year)

    if query:
        logsheets = logsheets.filter(
            Q(airfield__identifier__icontains=query)
            | Q(airfield__name__icontains=query)
            | Q(created_by__username__icontains=query)
            | Q(duty_officer__last_name__icontains=query)
            | Q(tow_pilot__last_name__icontains=query)
            | Q(duty_instructor__last_name__icontains=query)
        )
    # logsheets = logsheets.filter(airfield__identifier__icontains="VG55")

    logsheets = logsheets.order_by("-log_date", "-created_at")

    paginator = Paginator(logsheets, 25)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    from django.db.models.functions import ExtractYear

    # Get years from existing logsheets
    db_years = set(
        Logsheet.objects.annotate(year=ExtractYear("log_date"))
        .values_list("year", flat=True)
        .distinct()
    )
    # Always include the current year so users can access historical logsheets
    # even when no logsheets exist for the current year (fixes issue #466)
    current_year = timezone.now().year
    db_years.add(current_year)
    available_years = sorted(db_years, reverse=True)

    from .forms import CreateLogsheetForm

    site_config = SiteConfiguration.objects.first()

    # If a log_date is provided in GET, use it to prepopulate from duty roster
    log_date = request.GET.get("log_date")
    form = None
    if log_date:
        try:
            from datetime import datetime

            parsed_date = datetime.strptime(log_date, "%Y-%m-%d").date()
            form = CreateLogsheetForm(
                duty_assignment_date=parsed_date,
                initial={"log_date": parsed_date},
            )
        except (ValueError, TypeError) as e:
            logging.warning(f"Invalid date format provided: {log_date}, error: {e}")
            form = CreateLogsheetForm()
    else:
        form = CreateLogsheetForm()

    # Keep the list-page create modal in sync with /logsheet/create/
    # by providing the same day-level towplane roster formset and
    # start-tach prefill map.
    towplane_formset = LogsheetTowplaneFormSet(
        queryset=LogsheetTowplane.objects.none(),
        prefix="towplanes",
    )
    selected_log_date = _parse_log_date_value(
        form["log_date"].value(),
        fallback_date=date.today(),
    )
    towplanes_for_prefill = Towplane.objects.filter(is_active=True)
    for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
        towplanes_for_prefill = towplanes_for_prefill.exclude(
            n_number__iexact=virtual_n_number
        )
    towplane_start_tach_map = {
        str(towplane_id): f"{last_end:.2f}"
        for towplane_id, last_end in LogsheetTowplane.get_last_end_tach_map(
            towplanes_for_prefill,
            before_date=selected_log_date,
        ).items()
        if last_end is not None
    }

    from members.utils.membership import is_active_member

    has_active_member_access = bool(
        request.user.is_authenticated and is_active_member(request.user)
    )

    return render(
        request,
        "logsheet/logsheet_list.html",
        {
            "logsheets": page_obj.object_list,
            "query": query,
            "year": year,
            "page_obj": page_obj,
            "paginator": paginator,
            "available_years": available_years,
            "form": form,
            "towplane_formset": towplane_formset,
            "towplane_start_tach_map": towplane_start_tach_map,
            "can_issue_commercial_ticket": has_active_member_access
            and _can_issue_commercial_ticket(request.user)
            and bool(site_config and site_config.commercial_rides_enabled),
        },
    )


#################################################
# edit_flight

# This view handles the editing of an existing flight within a specific logsheet.
#
# It allows active members to:
# - Edit the details of a flight associated with a logsheet.
# - Prevent edits if the logsheet is finalized (unless the user is authorized).
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#    logsheet_pk (int): The primary key of the logsheet containing the flight.
#    flight_pk (int): The primary key of the flight to edit.
#
# Returns:
#    HttpResponse: Renders the flight editing form for GET requests.
#    HttpResponseRedirect: Redirects to the logsheet management page upon successful update of the flight.


@active_member_required
def edit_flight(request, logsheet_pk, flight_pk):
    logsheet = get_object_or_404(Logsheet, pk=logsheet_pk)
    flight = get_object_or_404(Flight, pk=flight_pk, logsheet=logsheet)

    # Only allow edits if user has permission
    from logsheet.utils.permissions import can_edit_logsheet

    if not can_edit_logsheet(request.user, logsheet):
        return HttpResponseForbidden("This logsheet is finalized and cannot be edited.")

    # Build sorted glider list for template
    from logsheet.models import Glider

    gliders = list(get_available_gliders())

    def glider_sort_key(g):
        group = (
            0
            if g.club_owned and g.is_active and g.seats == 2
            else (
                1
                if g.club_owned and g.is_active and g.seats == 1
                else 2 if not g.club_owned and g.is_active else 3
            )
        )
        if group == 2:
            # Private active: sort by contest number
            secondary = g.competition_number or ""
        else:
            secondary = g.n_number or g.competition_number or g.model or ""
        return (group, secondary)

    gliders_sorted = sorted(gliders, key=glider_sort_key)
    # Split into optgroup categories
    club_gliders = [g for g in gliders_sorted if g.club_owned and g.is_active]
    club_private = [g for g in gliders_sorted if not g.club_owned and g.is_active]
    inactive_gliders = [g for g in gliders_sorted if not g.is_active]
    config = SiteConfiguration.objects.first()
    commercial_rides_enabled = bool(config and config.commercial_rides_enabled)
    towplane_pilot_map = {
        str(row.towplane_id): {
            "pilot_id": row.tow_pilot_id,
            "pilot_name": row.tow_pilot.full_display_name if row.tow_pilot else None,
        }
        for row in logsheet.scheduled_towplanes.select_related("towplane", "tow_pilot")
    }

    def _setup_error_response(exc, *, unexpected=False):
        # Use the already-fetched config to avoid an extra DB query and potential
        # inconsistency if a row is created between the two calls.
        site_config_missing = not unexpected and config is None
        message = _flight_form_setup_error_message(
            exc, unexpected=unexpected, site_config_missing=site_config_missing
        )
        if unexpected:
            logger.exception(
                "Unexpected error initialising FlightForm in edit_flight: %s", exc
            )
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            error_code = (
                "flight_form_unexpected_error"
                if unexpected
                else "flight_form_setup_incomplete"
            )
            return JsonResponse(
                {"error": message, "error_code": error_code},
                status=500,
            )
        messages.error(request, message)
        return redirect("logsheet:manage", pk=logsheet.pk)

    if request.method == "POST":
        try:
            form = FlightForm(
                request.POST,
                instance=flight,
                logsheet=logsheet,
                available_gliders=gliders,
            )
        except ImproperlyConfigured as exc:
            return _setup_error_response(exc)
        except Exception as exc:
            return _setup_error_response(exc, unexpected=True)
        if form.is_valid():
            ticket_link_error = None
            with transaction.atomic():
                try:
                    existing_ride = flight.commercial_ride_record
                except CommercialRide.DoesNotExist:
                    existing_ride = None
                previous_ticket = existing_ride.ticket if existing_ride else None

                flight = form.save(commit=False)
                flight.commercial_ride = form.cleaned_data.get("commercial_ride", False)
                if not flight.airfield_id:
                    flight.airfield_id = logsheet.airfield_id
                if flight.commercial_ride:
                    flight.passenger = None
                    flight.passenger_name = ""
                flight.save()

                if flight.commercial_ride:
                    ticket_number = form.cleaned_data.get("ticket_number")
                    try:
                        _link_commercial_ticket_to_flight(
                            flight=flight,
                            ticket_number=ticket_number,
                        )
                    except ValidationError as exc:
                        ticket_link_error = get_validation_message(exc)
                        transaction.set_rollback(True)
                    else:
                        if previous_ticket:
                            try:
                                updated_ride = flight.commercial_ride_record
                            except CommercialRide.DoesNotExist:
                                updated_ride = None
                            if (
                                updated_ride
                                and updated_ride.ticket_id != previous_ticket.pk
                            ):
                                _release_pending_ticket_assignment(
                                    ticket=previous_ticket,
                                    flight=flight,
                                )
                elif existing_ride and flight.launch_time is None:
                    _release_pending_ticket_assignment(
                        ticket=previous_ticket,
                        flight=flight,
                    )
                    existing_ride.delete()
            if ticket_link_error:
                form.add_error("ticket_number", ticket_link_error)
                return _render_flight_form_error(
                    request,
                    form,
                    logsheet,
                    flight=flight,
                    club_gliders=club_gliders,
                    club_private=club_private,
                    inactive_gliders=inactive_gliders,
                    commercial_rides_enabled=commercial_rides_enabled,
                    towplane_pilot_map=towplane_pilot_map,
                )
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": True})
            messages.success(request, "Flight updated.")
            return redirect("logsheet:manage", pk=logsheet.pk)
        # Return form HTML with errors (AJAX or non-AJAX)
        return _render_flight_form_error(
            request,
            form,
            logsheet,
            flight=flight,
            club_gliders=club_gliders,
            club_private=club_private,
            inactive_gliders=inactive_gliders,
            commercial_rides_enabled=commercial_rides_enabled,
            towplane_pilot_map=towplane_pilot_map,
        )
    else:
        try:
            form = FlightForm(
                instance=flight, logsheet=logsheet, available_gliders=gliders
            )
        except ImproperlyConfigured as exc:
            return _setup_error_response(exc)
        except Exception as exc:
            return _setup_error_response(exc, unexpected=True)

    return _render_flight_form(
        request,
        form,
        logsheet,
        flight=flight,
        club_gliders=club_gliders,
        club_private=club_private,
        inactive_gliders=inactive_gliders,
        commercial_rides_enabled=commercial_rides_enabled,
        towplane_pilot_map=towplane_pilot_map,
    )


#################################################
# add_flight

# This view handles the addition of a new flight to a specific logsheet.
#
# It allows active members to:
# - Add a new flight to the logsheet if it is not finalized.
# - Display a form for entering flight details.
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#    logsheet_pk (int): The primary key of the logsheet to which the flight will be added.
#
# Returns:
#    HttpResponse: Renders the flight addition form for GET requests.
#    HttpResponseRedirect: Redirects to the logsheet management page upon successful addition of the flight.


def _find_existing_flight_by_client_token(logsheet, raw_client_token):
    """Lookup an existing flight by normalizing client_token consistently."""
    # Use the centralized normalize helper (matches Flight.clean() and add_flight)
    token = _normalize_client_token(raw_client_token)
    if not token:
        return None
    return Flight.objects.filter(
        logsheet=logsheet,
        client_token=token,
    ).first()


def _normalize_client_token(raw):
    """Normalize client_token: strip whitespace, convert empty/whitespace to None."""
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


@active_member_required
def add_flight(request, logsheet_pk):
    def _success_response():
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": True})
        return redirect("logsheet:manage", pk=logsheet.pk)

    logsheet = get_object_or_404(Logsheet, pk=logsheet_pk)

    from logsheet.models import Glider

    gliders = list(get_available_gliders())

    def glider_sort_key(g):
        group = (
            0
            if g.club_owned and g.is_active and g.seats == 2
            else (
                1
                if g.club_owned and g.is_active and g.seats == 1
                else 2 if not g.club_owned and g.is_active else 3
            )
        )
        if group == 2:
            secondary = g.competition_number or ""
        else:
            secondary = g.n_number or g.competition_number or g.model or ""
        return (group, secondary)

    gliders_sorted = sorted(gliders, key=glider_sort_key)
    club_gliders = [g for g in gliders_sorted if g.club_owned and g.is_active]
    club_private = [g for g in gliders_sorted if not g.club_owned and g.is_active]
    inactive_gliders = [g for g in gliders_sorted if not g.is_active]
    config = SiteConfiguration.objects.first()
    commercial_rides_enabled = bool(config and config.commercial_rides_enabled)
    towplane_pilot_map = {}
    for row in logsheet.scheduled_towplanes.select_related("towplane", "tow_pilot"):
        towplane_pilot_map[str(row.towplane_id)] = {
            "pilot_id": row.tow_pilot_id,
            "pilot_name": row.tow_pilot.full_display_name if row.tow_pilot else None,
        }

    def _setup_error_response(exc, *, unexpected=False):
        # Use the already-fetched config to avoid an extra DB query and potential
        # inconsistency if a row is created between the two calls.
        site_config_missing = not unexpected and config is None
        message = _flight_form_setup_error_message(
            exc, unexpected=unexpected, site_config_missing=site_config_missing
        )
        if unexpected:
            logger.exception(
                "Unexpected error initialising FlightForm in add_flight: %s", exc
            )
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            error_code = (
                "flight_form_unexpected_error"
                if unexpected
                else "flight_form_setup_incomplete"
            )
            return JsonResponse(
                {"error": message, "error_code": error_code},
                status=500,
            )
        messages.error(request, message)
        return redirect("logsheet:manage", pk=logsheet.pk)

    if request.method == "POST":
        try:
            form = FlightForm(
                request.POST, logsheet=logsheet, available_gliders=gliders
            )
        except ImproperlyConfigured as exc:
            return _setup_error_response(exc)
        except Exception as exc:
            return _setup_error_response(exc, unexpected=True)
        raw_client_token = request.POST.get("client_token", "")
        client_token = _normalize_client_token(raw_client_token)
        client_token_max_length = Flight._meta.get_field("client_token").max_length
        if (
            client_token
            and client_token_max_length is not None
            and len(client_token) > client_token_max_length
        ):
            form.add_error(
                None,
                (
                    "Invalid submission token. Please retry from the form "
                    f"(maximum {client_token_max_length} characters)."
                ),
            )
            return _render_flight_form_error(
                request,
                form,
                logsheet,
                mode="add",
                club_gliders=club_gliders,
                club_private=club_private,
                inactive_gliders=inactive_gliders,
                commercial_rides_enabled=commercial_rides_enabled,
                towplane_pilot_map=towplane_pilot_map,
            )
        if client_token and _find_existing_flight_by_client_token(
            logsheet, client_token
        ):
            return _success_response()
        if form.is_valid():
            ticket_link_error = None
            with transaction.atomic():
                flight = form.save(commit=False)
                flight.logsheet = logsheet
                flight.client_token = client_token or None
                flight.commercial_ride = form.cleaned_data.get("commercial_ride", False)
                if not flight.airfield_id:
                    flight.airfield_id = logsheet.airfield_id
                if flight.commercial_ride:
                    flight.passenger = None
                    flight.passenger_name = ""
                try:
                    with transaction.atomic():  # Nested savepoint for save only
                        flight.save()
                except IntegrityError:
                    if client_token and _find_existing_flight_by_client_token(
                        logsheet, client_token
                    ):
                        return _success_response()
                    raise

                if flight.commercial_ride:
                    ticket_number = form.cleaned_data.get("ticket_number")
                    try:
                        _link_commercial_ticket_to_flight(
                            flight=flight,
                            ticket_number=ticket_number,
                        )
                    except ValidationError as exc:
                        ticket_link_error = get_validation_message(exc)
                        transaction.set_rollback(True)
            if ticket_link_error:
                form.add_error("ticket_number", ticket_link_error)
                return _render_flight_form_error(
                    request,
                    form,
                    logsheet,
                    mode="add",
                    club_gliders=club_gliders,
                    club_private=club_private,
                    inactive_gliders=inactive_gliders,
                    commercial_rides_enabled=commercial_rides_enabled,
                    towplane_pilot_map=towplane_pilot_map,
                )
            return _success_response()
        # Return form HTML with errors (AJAX or non-AJAX)
        return _render_flight_form_error(
            request,
            form,
            logsheet,
            mode="add",
            club_gliders=club_gliders,
            club_private=club_private,
            inactive_gliders=inactive_gliders,
            commercial_rides_enabled=commercial_rides_enabled,
            towplane_pilot_map=towplane_pilot_map,
        )
    else:
        initial = {}
        if logsheet.tow_pilot_id:
            initial["tow_pilot"] = logsheet.tow_pilot_id
        if logsheet.default_towplane_id:
            initial["towplane"] = logsheet.default_towplane_id

        try:
            form = FlightForm(
                initial=initial, logsheet=logsheet, available_gliders=gliders
            )
        except ImproperlyConfigured as exc:
            return _setup_error_response(exc)
        except Exception as exc:
            return _setup_error_response(exc, unexpected=True)

    return _render_flight_form(
        request,
        form,
        logsheet,
        mode="add",
        club_gliders=club_gliders,
        club_private=club_private,
        inactive_gliders=inactive_gliders,
        commercial_rides_enabled=commercial_rides_enabled,
        towplane_pilot_map=towplane_pilot_map,
    )


#################################################
# delete_flight

# This view handles the deletion of a flight from a specific logsheet.
#
# Decorators:
# - @require_POST: Ensures that this view can only be accessed via a POST request, preventing accidental deletions through GET requests.
# - @active_member_required: Restricts access to active members only, ensuring that only authorized users can perform this action.
#
# Functionality:
# - Deletes a flight associated with a logsheet if the logsheet is not finalized.
# - Prevents deletion of flights from finalized logsheets to maintain data integrity.
# - Displays a success message upon successful deletion.
#
# Args:
#    request (HttpRequest): The HTTP request object containing metadata about the request.
#    logsheet_pk (int): The primary key of the logsheet containing the flight.
#    flight_pk (int): The primary key of the flight to delete.
#
# Returns:
#    HttpResponseForbidden: If the logsheet is finalized, deletion is forbidden.
#    HttpResponseRedirect: Redirects to the logsheet management page after successful deletion.


@require_POST
@active_member_required
def delete_flight(request, logsheet_pk, flight_pk):
    logsheet = get_object_or_404(Logsheet, pk=logsheet_pk)
    flight = get_object_or_404(Flight, pk=flight_pk, logsheet=logsheet)

    if logsheet.finalized:
        return HttpResponseForbidden("Cannot delete a finalized flight.")

    flight.delete()
    messages.success(request, "Flight deleted.")
    return redirect("logsheet:manage", pk=logsheet_pk)


#################################################
# manage_logsheet_finances
#
# Purpose:
# Handles the financial management of a specific logsheet.
# Allows active members to:
# - View detailed breakdowns of flight costs.
# - Display actual costs if finalized, or calculated costs if pending.
# - Summarize financial data per pilot: flights, tow costs, rental costs, total costs.
# - Calculate and distribute charges per member, accounting for split-payment arrangements.
# - Update payment methods and notes for each responsible member.
# - Finalize the logsheet, locking in all costs and validating payment information.
#
# Internal Methods:
# - flight_costs(flight): Returns tow, rental, and total costs depending on finalization state.
#
# POST Handling:
# - "Finalize" request:
#   - Verifies all responsible members have payment methods.
#   - Locks in flight costs.
#   - Marks the logsheet as finalized.
# - "Update" request:
#   - Saves updated payment methods and notes per member.
#
# Args:
# - request (HttpRequest): The incoming HTTP request (GET or POST).
# - pk (int): Primary key of the logsheet to manage.
#
# Returns:
# - HttpResponse: Renders the financial management page with cost breakdowns, summaries, and member charges.
#################################################


@active_member_required
def add_member_charge(request, logsheet_pk):
    """Add a miscellaneous charge to a logsheet."""
    from django.core.exceptions import ValidationError

    logsheet = get_object_or_404(Logsheet, pk=logsheet_pk)

    # Prevent adding charges to finalized logsheets
    if logsheet.finalized:
        messages.error(request, "Cannot add charges to a finalized logsheet.")
        return redirect("logsheet:manage_logsheet_finances", pk=logsheet_pk)

    if request.method == "POST":
        form = MemberChargeForm(request.POST)
        if form.is_valid():
            charge = form.save(commit=False)
            charge.logsheet = logsheet
            charge.entered_by = request.user
            charge.date = logsheet.log_date
            try:
                charge.save()
                messages.success(
                    request,
                    f"Added {charge.chargeable_item.name} charge for "
                    f"{charge.member.get_full_name()}.",
                )
                return redirect("logsheet:manage_logsheet_finances", pk=logsheet_pk)
            except ValidationError as e:
                # Attach model validation errors to the form
                form.add_error(None, e)
                # Fall through to re-render the form
    else:
        form = MemberChargeForm()

    return render(
        request,
        "logsheet/add_member_charge.html",
        {
            "form": form,
            "logsheet": logsheet,
        },
    )


#################################################
# delete_member_charge
#
# Issue #615: Delete a miscellaneous charge from a logsheet.
# Only allowed on non-finalized logsheets.
#
# Args:
# - request (HttpRequest): The incoming HTTP request (POST only).
# - logsheet_pk (int): Primary key of the logsheet.
# - charge_pk (int): Primary key of the charge to delete.
#
# Returns:
# - HttpResponse: Redirects to the finances view.
#################################################


@require_POST
@active_member_required
def delete_member_charge(request, logsheet_pk, charge_pk):
    """Delete a miscellaneous charge from a logsheet."""
    logsheet = get_object_or_404(Logsheet, pk=logsheet_pk)
    charge = get_object_or_404(MemberCharge, pk=charge_pk, logsheet=logsheet)

    if logsheet.finalized:
        messages.error(request, "Cannot delete charges from a finalized logsheet.")
    else:
        item_name = charge.chargeable_item.name
        member_name = charge.member.get_full_name()
        charge.delete()
        messages.success(
            request,
            f"Deleted {item_name} charge for {member_name}.",
        )

    return redirect("logsheet:manage_logsheet_finances", pk=logsheet_pk)


@active_member_required
def manage_logsheet_finances(request, pk):
    # For split modal: all members, grouped by active/non-active
    from members.models import Member

    # Use centralized helper for active membership status filtering
    from members.utils.membership import get_active_membership_statuses

    active_status_names = get_active_membership_statuses()
    active_members = Member.objects.filter(
        membership_status__in=active_status_names
    ).order_by("last_name", "first_name")
    inactive_members = Member.objects.exclude(
        membership_status__in=active_status_names
    ).order_by("last_name", "first_name")

    logsheet = get_object_or_404(Logsheet, pk=pk)

    # Trim-consistent guest detection: a flight is a guest flight iff its
    # guest_pilot_name is non-NULL AND non-blank after trimming. This matches
    # the billing layer (get_billing_allocations / finalization), which uses
    # `.strip()` — so a whitespace-only value is treated as a *member* flight,
    # never a guest flight. Filter in Python for correctness and simplicity.
    all_non_commercial = list(
        logsheet.flights.select_related(
            "pilot", "instructor", "glider", "towplane", "split_with"
        ).exclude(Q(commercial_ride=True))
    )
    flights = [f for f in all_non_commercial if not (f.guest_pilot_name or "").strip()]
    guest_flights = [
        f for f in all_non_commercial if (f.guest_pilot_name or "").strip()
    ]

    # Get towplane rental costs for this logsheet
    # OPTIMIZATION: select_related for FKs; prefetch per-renter charges (Issue #968)
    towplane_closeouts = (
        logsheet.towplane_closeouts.select_related("towplane", "rental_charged_to")
        .prefetch_related("rental_charges__member")
        .all()
    )

    # OPTIMIZATION: Cache SiteConfiguration to avoid N+1 queries when processing retrieve flights
    # (Issue #66 - retrieve flights may query SiteConfiguration to check waiver settings)
    from siteconfig.models import SiteConfiguration

    site_config = SiteConfiguration.objects.first()
    allow_towplane_rental = bool(site_config and site_config.allow_towplane_rental)

    # Pre-cache config on every non-commercial Flight instance (both member and
    # guest flights) to avoid a SiteConfiguration query per row, including in
    # the guest-payment build loop where flight_costs() reads it.
    for flight in all_non_commercial:
        flight._site_config_cache = site_config

    # Use locked-in values if finalized, else use capped property
    def flight_costs(f):
        finalized_instruction = f.instruction_fee_actual or 0
        finalized_total = (
            (f.tow_cost_actual or 0)
            + (f.rental_cost_actual or 0)
            + (finalized_instruction or 0)
        )
        return {
            "tow": f.tow_cost_actual if logsheet.finalized else f.tow_cost_calculated,
            "rental": f.rental_cost_actual if logsheet.finalized else f.rental_cost,
            "instruction": (
                finalized_instruction
                if logsheet.finalized
                else f.instruction_fee_calculated
            ),
            "total": (
                finalized_total
                if logsheet.finalized
                else (
                    (f.tow_cost_calculated or 0)
                    + (f.rental_cost or 0)
                    + (f.instruction_fee_calculated or 0)
                )
            ),
        }

    # Summary by Flight and day totals cover every non-commercial flight,
    # including guest flights: they are still real tow/rental/instruction
    # costs and must be reflected in the daily summary. Guest-flight costs
    # are NOT charged to the pilot (the billing layer returns no allocation
    # for them) — they are settled via the guest-payment section below — so
    # pilot_summary / member_charges stay scoped to the non-guest `flights`.
    flight_data = []
    total_tow = total_rental = total_instruction = total_towplane_rental = total_sum = 0

    for flight in all_non_commercial:
        costs = flight_costs(flight)
        flight_data.append((flight, costs))
        total_tow += costs["tow"] or 0
        total_rental += costs["rental"] or 0
        total_instruction += costs["instruction"] or 0
        total_sum += costs["total"] or 0

    guest_payment_data = []
    if not logsheet.finalized:
        # Mutate guest-payment rows only before finalization; once finalized the
        # posted ledger entries are immutable and the rows must remain frozen.
        for guest_flight in guest_flights:
            computed_total = quantize_currency(flight_costs(guest_flight)["total"])
            guest_payment, created = LogsheetGuestPayment.objects.get_or_create(
                logsheet=logsheet,
                flight=guest_flight,
                defaults={
                    "guest_name": guest_flight.guest_pilot_name.strip(),
                    "amount": computed_total,
                    "responsible_member": guest_flight.pilot,
                },
            )
            if not created:
                # Keep user-edited responsible_member/payment_method/note intact,
                # but re-sync the derived fields (amount, guest_name) with the
                # current flight costs so a stale amount is never carried into
                # finalization.
                guest_payment.guest_name = guest_flight.guest_pilot_name.strip()
                guest_payment.amount = computed_total
                guest_payment.save(update_fields=["guest_name", "amount"])
            # A non-positive total (fresh or pre-existing) cannot be posted to
            # the ledger (LedgerEntry enforces amount > 0), so drop it.
            if guest_payment.amount <= 0:
                guest_payment.delete()
                continue
            guest_payment_data.append(guest_payment)
    else:
        # Read-only: display existing guest-payment rows as they were at
        # posting time. Do not create, update, or delete any rows. Scoped to the
        # same guest flights the non-finalized path would show, for consistency.
        guest_payment_data = list(
            LogsheetGuestPayment.objects.filter(
                logsheet=logsheet,
                flight_id__in=[f.pk for f in guest_flights],
            )
            .select_related("flight", "responsible_member")
            .order_by("pk")
        )

    # Add towplane rental costs
    towplane_data = []
    if allow_towplane_rental:
        for closeout in towplane_closeouts:
            rental_cost = closeout.rental_cost or 0
            towplane_data.append((closeout, rental_cost))
            total_towplane_rental += rental_cost

    total_sum += total_towplane_rental

    from collections import defaultdict
    from decimal import Decimal

    from .models import LogsheetPayment

    # Reuse the costs already computed for the per-flight summary so every
    # derived summary (pilot totals, member charges) uses the exact same
    # values and we avoid recomputing flight_costs per flight.
    costs_by_flight = {flight: costs for flight, costs in flight_data}

    # Summary per pilot
    pilot_summary = defaultdict(
        lambda: {"count": 0, "tow": 0, "rental": 0, "instruction": 0, "total": 0}
    )
    for flight in flights:
        costs = costs_by_flight[flight]
        pilot = flight.pilot
        if pilot:
            summary = pilot_summary[pilot]
            summary["count"] += 1
            summary["tow"] += costs["tow"] or 0
            summary["rental"] += costs["rental"] or 0
            summary["instruction"] += costs["instruction"] or 0
            summary["total"] += costs["total"] or 0

    # Who pays what?
    member_charges = defaultdict(
        lambda: {
            "tow": Decimal("0.00"),
            "rental": Decimal("0.00"),
            "instruction": Decimal("0.00"),
            "towplane_rental": Decimal("0.00"),
            "misc_charges": Decimal("0.00"),
            "total": Decimal("0.00"),
        }
    )
    for flight in flights:
        costs = costs_by_flight[flight]
        tow = costs["tow"] or Decimal("0.00")
        rental = costs["rental"] or Decimal("0.00")
        instruction = costs["instruction"] or Decimal("0.00")

        # IMPORTANT: Equivalent split logic is still implemented in
        # manage_logsheet_finances.html (JavaScript) for client-side preview
        # recalculation. Keep these rules in sync when changing behavior.
        allocations = split_flight_costs(
            flight.pilot,
            flight.split_with,
            flight.split_type,
            tow,
            rental,
            instruction,
        )
        for charged_member, split_values in allocations.items():
            if not charged_member:
                continue
            tow_split = quantize_currency(split_values["tow"])
            rental_split = quantize_currency(split_values["rental"])
            instruction_split = quantize_currency(split_values.get("instruction"))
            member_charges[charged_member]["tow"] += tow_split
            member_charges[charged_member]["rental"] += rental_split
            member_charges[charged_member]["instruction"] += instruction_split

    # Add towplane rental costs to member charges (per-renter, Issue #968).
    # Each TowplaneRentalCharge row attributes this member's share of the
    # towplane rental to their member_charges. Falls back to the legacy
    # single-renter closeout fields for pre-migration data.
    if allow_towplane_rental:
        for closeout in towplane_closeouts:
            charges = list(closeout.rental_charges.all())
            if charges:
                for rc in charges:
                    cost = rc.cost or Decimal("0.00")
                    if cost > 0 and rc.member:
                        member_charges[rc.member]["towplane_rental"] += cost
            elif closeout.rental_charged_to:
                cost = closeout.rental_cost or Decimal("0.00")
                if cost > 0:
                    member_charges[closeout.rental_charged_to][
                        "towplane_rental"
                    ] += cost

    # Add miscellaneous charges (Issue #66, #413)
    misc_charges_qs = MemberCharge.objects.filter(logsheet=logsheet).select_related(
        "member", "chargeable_item"
    )
    misc_charges_data = list(misc_charges_qs)  # Store for template display
    total_misc_charges = Decimal("0.00")
    for charge in misc_charges_data:
        member_charges[charge.member]["misc_charges"] += charge.total_price
        total_misc_charges += charge.total_price

    # Add combined totals
    for summary in member_charges.values():
        summary["total"] = (
            summary["tow"]
            + summary["rental"]
            + summary["instruction"]
            + summary["towplane_rental"]
            + summary["misc_charges"]
        )

    # OPTIMIZATION: Bulk fetch existing payments to avoid N+1 queries
    existing_payments = {
        payment.member_id: payment
        for payment in LogsheetPayment.objects.filter(
            logsheet=logsheet, member__in=member_charges.keys()
        ).select_related("member")
    }

    # Create missing payments in bulk
    missing_payment_members = [
        member for member in member_charges.keys() if member.id not in existing_payments
    ]
    if missing_payment_members:
        new_payments = LogsheetPayment.objects.bulk_create(
            [
                LogsheetPayment(logsheet=logsheet, member=member)
                for member in missing_payment_members
            ]
        )
        # Add new payments to existing_payments dict
        for payment in new_payments:
            existing_payments[payment.member_id] = payment

    member_payment_data = []
    for member in member_charges:
        summary = member_charges[member]
        payment = existing_payments.get(member.id)
        member_payment_data.append(
            {
                "member": member,
                "amount": summary["total"],
                "payment_method": payment.payment_method if payment else None,
                "note": payment.note if payment else "",
            }
        )
    if request.method == "POST":
        # Guest-payment rows are frozen once finalized; do not allow crafted
        # POSTs to alter settlement details after ledger entries are posted.
        if not logsheet.finalized:
            for guest_payment in guest_payment_data:
                # The select always posts a value (blank when "Select member" is
                # chosen), so .get() returns "" rather than None for a clear.
                raw_responsible_member_id = request.POST.get(
                    f"guest_responsible_member_{guest_payment.pk}"
                )
                # Resolve the selected responsible member safely:
                #   - blank ""      -> clear the value (None). The finalize check
                #     then correctly flags the guest as missing a member.
                #   - valid member  -> assign that member.
                #   - non-blank but non-integer, or a pk with no matching member
                #     -> leave the existing value intact so a crafted FK cannot
                #     500 on save or bypass the finalize check.
                if raw_responsible_member_id == "":
                    guest_payment.responsible_member = None
                else:
                    try:
                        member_pk = int(raw_responsible_member_id)
                    except (TypeError, ValueError):
                        member_pk = None
                    if member_pk is not None:
                        member = Member.objects.filter(pk=member_pk).first()
                        if member is not None:
                            guest_payment.responsible_member = member
                        # else: unknown member; keep the prior value
                # Validate the posted payment method:
                #   - blank ""     -> clear to None (user explicitly chose "Select method")
                #   - valid code   -> assign (cash / check / zelle)
                #   - unknown code -> leave the existing value intact so a crafted
                #     POST cannot store a value that post_guest_payment_pending
                #     will later reject, producing a confusing finalize failure.
                allowed_methods = {
                    code for code, _ in LogsheetGuestPayment.PAYMENT_METHOD_CHOICES
                }
                raw_payment_method = request.POST.get(
                    f"guest_payment_method_{guest_payment.pk}"
                )
                if raw_payment_method == "":
                    guest_payment.payment_method = None
                elif raw_payment_method in allowed_methods:
                    guest_payment.payment_method = raw_payment_method
                # else: unknown value; keep the prior value
                note_max_length = LogsheetGuestPayment._meta.get_field(
                    "note"
                ).max_length
                guest_payment.note = request.POST.get(
                    f"guest_payment_note_{guest_payment.pk}", ""
                ).strip()[:note_max_length]
                guest_payment.save(
                    update_fields=["responsible_member", "payment_method", "note"]
                )

        if "finalize" in request.POST:
            if logsheet.finalized:
                messages.info(request, "This logsheet has already been finalized.")
                return redirect("logsheet:manage", pk=logsheet.pk)

            # Check that all responsible members have a payment method
            responsible_members = set()

            for flight in flights:
                if flight.commercial_ride:
                    continue
                pilot = flight.pilot
                partner = flight.split_with
                split = flight.split_type

                if partner and split == "full":
                    responsible_members.add(partner)
                elif partner and split in ("even", "tow", "rental"):
                    responsible_members.update([pilot, partner])
                elif pilot:
                    responsible_members.add(pilot)

            if allow_towplane_rental:
                # Add members responsible for towplane rental charges (Issue #968).
                # Prefer per-renter charges; fall back to legacy single renter.
                for closeout in towplane_closeouts:
                    rental_cost = closeout.rental_cost or Decimal("0.00")
                    if rental_cost <= 0:
                        continue
                    charge_rows = list(closeout.rental_charges.all())
                    if charge_rows:
                        for rc in charge_rows:
                            if rc.member and rc.hours and rc.hours > 0:
                                responsible_members.add(rc.member)
                    elif closeout.rental_charged_to:
                        responsible_members.add(closeout.rental_charged_to)

            # Add members responsible for miscellaneous charges (Issue #66, #413)
            for charge in misc_charges_data:
                responsible_members.add(charge.member)

            missing = []
            for member in responsible_members:
                try:
                    payment = LogsheetPayment.objects.get(
                        logsheet=logsheet, member=member
                    )
                    if not payment.payment_method:
                        missing.append(member.full_display_name)
                except LogsheetPayment.DoesNotExist:
                    missing.append(member.full_display_name)

            if missing:
                messages.error(
                    request,
                    "Cannot finalize. Missing payment method for: "
                    + ", ".join(missing),
                )
                return redirect("logsheet:manage_logsheet_finances", pk=logsheet.pk)

            guest_missing = [
                payment
                for payment in guest_payment_data
                if not payment.responsible_member_id or not payment.payment_method
            ]
            if guest_missing:
                messages.error(
                    request,
                    "Cannot finalize. Every guest flight needs a responsible member "
                    "and payment method.",
                )
                return redirect("logsheet:manage_logsheet_finances", pk=logsheet.pk)

            try:
                finalized = finalize_logsheet_financials(
                    logsheet_id=logsheet.pk,
                    actor=request.user,
                    enqueue_summary=enqueue_finalization_summary_email_job,
                )
            except ValidationError as exc:
                # finalize_logsheet_financials is @transaction.atomic, so a
                # ValidationError raised inside it already rolls back its
                # writes. Surface the service's completeness failure as a
                # user error instead of a 500.
                messages.error(
                    request,
                    f"Cannot finalize. {get_validation_message(exc)}",
                )
                return redirect("logsheet:manage_logsheet_finances", pk=logsheet.pk)

            if not finalized:
                messages.info(request, "This logsheet has already been finalized.")
                return redirect("logsheet:manage", pk=logsheet.pk)

            messages.success(
                request, "Logsheet has been finalized and all costs locked in."
            )
            return redirect("logsheet:manage", pk=logsheet.pk)

        else:
            # OPTIMIZATION: Bulk update payments to avoid N individual saves
            payment_updates = []
            for entry in member_payment_data:
                member = entry["member"]
                payment = existing_payments.get(member.id)
                if payment:
                    payment_method = request.POST.get(f"payment_method_{member.id}")
                    note = request.POST.get(f"note_{member.id}", "").strip()
                    payment.payment_method = payment_method or None
                    payment.note = note
                    payment_updates.append(payment)

            # Bulk update all payments
            if payment_updates:
                LogsheetPayment.objects.bulk_update(
                    payment_updates, ["payment_method", "note"]
                )

            messages.success(request, "Payment methods updated.")
            return redirect("logsheet:manage", pk=logsheet.pk)

    # Sort pilot_summary by pilot last name
    pilot_summary_sorted = sorted(
        pilot_summary.items(),
        key=lambda item: (item[0].last_name or "", item[0].first_name or ""),
    )
    # Sort member_charges by member last name
    member_charges_sorted = sorted(
        member_charges.items(),
        key=lambda item: (item[0].last_name or "", item[0].first_name or ""),
    )
    # Sort member_payment_data by member last name
    member_payment_data_sorted = sorted(
        member_payment_data,
        key=lambda row: (
            getattr(row["member"], "last_name", ""),
            getattr(row["member"], "first_name", ""),
        ),
    )
    # Sort flight_data by pilot last name (handle None pilot)
    flight_data_sorted = sorted(
        flight_data,
        key=lambda fc: (
            (fc[0].pilot.last_name if fc[0].pilot else ""),
            (fc[0].pilot.first_name if fc[0].pilot else ""),
        ),
    )

    # Reuse cached SiteConfiguration to avoid extra DB lookups.
    rental_enabled = site_config.allow_towplane_rental if site_config else False
    treasurer_title = site_config.treasurer_title if site_config else "Treasurer"
    # The Instruction column/total reflects every non-commercial flight's
    # instruction fees — guest flights included — because total_instruction
    # (and the per-flight totals) already sum over all of them. Key the
    # display flag off total_instruction so the column is always shown
    # exactly when the footer total is non-zero, avoiding a misleading
    # breakdown when instruction exists only on guest flights.
    instruction_fees_present = total_instruction > Decimal("0.00")
    can_review_split_requests = has_logsheet_finance_access(request.user)
    pending_split_request_count = 0
    if can_review_split_requests:
        pending_split_request_count = FlightSplitRequest.objects.filter(
            status__in=(
                FlightSplitRequest.Status.PENDING,
                FlightSplitRequest.Status.LOCKED,
            ),
            expires_at__gt=timezone.now(),
        ).count()

    context = {
        "logsheet": logsheet,
        "flight_data_sorted": flight_data_sorted,
        "flight_data": flight_data,  # Added for test compatibility
        "towplane_data": towplane_data,
        "total_tow": total_tow,
        "total_rental": total_rental,
        "total_instruction": total_instruction,
        "total_towplane_rental": total_towplane_rental,
        "total_misc_charges": total_misc_charges,
        "total_sum": total_sum + total_misc_charges,
        "pilot_summary_sorted": pilot_summary_sorted,
        "member_charges_sorted": member_charges_sorted,
        "member_payment_data_sorted": member_payment_data_sorted,
        "guest_payment_data_sorted": sorted(
            guest_payment_data,
            key=lambda payment: (
                payment.guest_name.lower(),
                payment.flight_id,
            ),
        ),
        "responsible_member_choices": list(active_members) + list(inactive_members),
        "misc_charges_data": misc_charges_data,
        "active_members": active_members,
        "inactive_members": inactive_members,
        "towplane_rental_enabled": rental_enabled,
        "treasurer_title": treasurer_title,
        "instruction_fees_present": instruction_fees_present,
        "can_review_split_requests": can_review_split_requests,
        "pending_split_request_count": pending_split_request_count,
    }

    return render(request, "logsheet/manage_logsheet_finances.html", context)


#################################################
# edit_logsheet_closeout
#
# Purpose:
# Allows active members to edit the closeout information for a specific logsheet.
# Updates include final duty crew assignments, towplane closeouts, and maintenance issues.
# Editing is blocked if the logsheet is finalized, unless the user is authorized.
#
# Behavior:
# - Ensures that each towplane used on the logsheet has a TowplaneCloseout record.
# - Displays forms for:
#   - Logsheet closeout information (essay, end-of-day notes, etc.)
#   - Duty crew updates (Duty Officer, Assistant, Instructor, etc.)
#   - Towplane closeouts (tach times, maintenance notes)
# - Processes POST submissions for all three form sections.
# - Saves updates and redirects to the logsheet management page on success.
#
# Args:
# - request (HttpRequest): The incoming HTTP request (GET or POST).
# - pk (int): Primary key of the logsheet to edit.
#
# Returns:
# - HttpResponse: Renders the closeout editing form page or redirects after successful save.
#################################################


@active_member_required
def edit_logsheet_closeout(request, pk):
    logsheet = get_object_or_404(Logsheet, pk=pk)
    closeout, _ = LogsheetCloseout.objects.get_or_create(logsheet=logsheet)
    maintenance_issues = MaintenanceIssue.objects.filter(
        logsheet=logsheet
    ).select_related("reported_by", "glider", "towplane")

    from logsheet.utils.permissions import can_edit_logsheet

    if not can_edit_logsheet(request.user, logsheet):
        return HttpResponseForbidden("This logsheet is finalized and cannot be edited.")
    site_config = SiteConfiguration.objects.first()
    roster_member_ordering = (
        get_member_name_ordering(site_config)
        if site_config
        else ("last_name", "first_name")
    )
    roster_form_kwargs = {
        "allow_grounded_instance": True,
        "site_config": site_config,
        "towplane_options": get_roster_towplane_options(),
        "tow_pilot_options": [
            (
                tuple(getattr(member, field) for field in roster_member_ordering),
                member.pk,
                str(member),
            )
            for member in get_active_members_with_role(
                "towpilot", site_config=site_config
            )
        ],
    }

    # Get all relevant towplanes and create closeouts
    from logsheet.utils.towplane_utils import get_relevant_towplanes

    relevant_towplanes = get_relevant_towplanes(logsheet)
    # Materialize towplane IDs once to avoid redundant DB queries
    relevant_towplane_ids = list(relevant_towplanes.values_list("pk", flat=True))
    roster_submitted = request.method == "POST" and (
        "roster-TOTAL_FORMS" in request.POST
    )

    closeouts_by_towplane = {
        closeout.towplane_id: closeout
        for closeout in TowplaneCloseout.objects.filter(
            logsheet=logsheet, towplane_id__in=relevant_towplane_ids
        )
    }
    missing_towplane_ids = [
        towplane_id
        for towplane_id in relevant_towplane_ids
        if towplane_id not in closeouts_by_towplane
    ]
    if missing_towplane_ids:
        TowplaneCloseout.objects.bulk_create(
            [
                TowplaneCloseout(logsheet=logsheet, towplane_id=towplane_id)
                for towplane_id in missing_towplane_ids
            ],
            ignore_conflicts=True,
        )
        closeouts_by_towplane = {
            closeout.towplane_id: closeout
            for closeout in TowplaneCloseout.objects.filter(
                logsheet=logsheet, towplane_id__in=relevant_towplane_ids
            )
        }

    if not roster_submitted and relevant_towplane_ids:
        roster_start_tachs = dict(
            LogsheetTowplane.objects.filter(
                logsheet=logsheet,
                towplane_id__in=relevant_towplane_ids,
            ).values_list("towplane_id", "start_tach")
        )
        seeded_closeouts = []
        for towplane_id, towplane_closeout in closeouts_by_towplane.items():
            roster_start_tach = roster_start_tachs.get(towplane_id)
            if (
                towplane_closeout.start_tach is None
                and not towplane_closeout.start_tach_manually_cleared
                and roster_start_tach is not None
            ):
                towplane_closeout.start_tach = roster_start_tach
                towplane_closeout.start_tach_auto_derived_from_roster = True
                towplane_closeout.start_tach_manually_cleared = False
                if towplane_closeout.end_tach is None:
                    towplane_closeout.tach_time = None
                else:
                    elapsed_tach = max(
                        Decimal(str(towplane_closeout.end_tach))
                        - Decimal(str(roster_start_tach)),
                        Decimal("0.00"),
                    )
                    towplane_closeout.tach_time = elapsed_tach.quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                seeded_closeouts.append(towplane_closeout)
        if seeded_closeouts:
            TowplaneCloseout.objects.bulk_update(
                seeded_closeouts,
                [
                    "start_tach",
                    "start_tach_auto_derived_from_roster",
                    "start_tach_manually_cleared",
                    "tach_time",
                ],
            )

    # Build formset for towplane closeouts - include all closeouts for this logsheet
    # This keeps any existing (possibly stale) closeouts visible so they can be reviewed and adjusted
    # Run cleanup_virtual_towplane_closeouts management command to remove truly stale virtual towplane closeouts
    queryset = (
        TowplaneCloseout.objects.filter(logsheet=logsheet)
        .select_related("towplane")
        .prefetch_related("rental_charges")
    )
    formset_class = TowplaneCloseoutFormSet
    closeout_form_kwargs = {
        "queryset": queryset,
        "form_kwargs": {
            "towplane_choices": get_towplane_closeout_choices(),
            "allow_oil_entry": logsheet.log_date <= timezone.localdate(),
        },
    }

    # Rental charges are enabled only when site config allows them.
    _rental_on = _rental_enabled(site_config)
    rental_member_options = (
        [(member.pk, str(member)) for member in get_active_members(site_config)]
        if _rental_on
        else None
    )

    def _build_rental_formsets(target_formset, is_post):
        """Build one rental-charge formset per closeout form in *target_formset*.

        Each nested formset gets a stable, unique prefix ``rc-<index>`` so its
        management form fields do not collide with the closeout formset's
        ``form-TOTAL_FORMS`` etc. The prefix uses the closeout form's index
        (not the closeout pk) so it is stable even for closeouts that have not
        been saved yet (newly added rows). The rental formset is attached to the
        closeout form as ``.rental_formset`` for template access.
        """
        built = []
        if not _rental_on:
            return built
        for i, cform in enumerate(target_formset.forms):
            rc_queryset = cform.instance.rental_charges.all()
            kwargs = {
                "queryset": rc_queryset,
                "prefix": f"rc-{i}",
                "form_kwargs": {
                    "site_config": site_config,
                    "member_options": rental_member_options if not is_post else None,
                },
            }
            if is_post:
                kwargs["data"] = request.POST
            rc_formset = TowplaneRentalChargeFormSet(**kwargs)
            # ``closeout`` is not a form field, so pin each rental charge
            # instance to its parent closeout. This matters for new/extra
            # rows (their instance has closeout=None until set here). By the
            # time the rental formset is saved (after the closeout formset),
            # the closeout instance has a pk.
            for rcf in rc_formset.forms:
                rcf.instance.closeout = cform.instance
            built.append(rc_formset)
            cform.rental_formset = rc_formset
        return built

    # Roster formset: per-day towplane→pilot + start_tach.
    # Only validate when the client submitted management form fields — keeps
    # backwards-compat with older form submissions (e.g. existing tests and
    # the "Add towplane for rental" mini form that doesn't include the roster).
    roster_queryset = LogsheetTowplane.objects.filter(logsheet=logsheet).select_related(
        "towplane", "tow_pilot"
    )
    prior_closeout_start_tach = dict(queryset.values_list("towplane_id", "start_tach"))
    roster_prefix = "roster"

    if request.method == "POST":
        form = LogsheetCloseoutForm(request.POST, instance=closeout)
        duty_form = LogsheetDutyCrewForm(
            request.POST, instance=logsheet, site_config=site_config
        )
        formset = formset_class(request.POST, **closeout_form_kwargs)
        if roster_submitted:
            roster_formset = LogsheetTowplaneFormSet(
                request.POST,
                queryset=roster_queryset,
                prefix=roster_prefix,
                form_kwargs=roster_form_kwargs,
            )
        else:
            roster_formset = LogsheetTowplaneFormSet(
                queryset=roster_queryset,
                prefix=roster_prefix,
                form_kwargs=roster_form_kwargs,
            )

        form_valid = form.is_valid()
        duty_form_valid = duty_form.is_valid()
        closeout_formset_valid = formset.is_valid()
        roster_formset_valid = True
        if roster_submitted:
            roster_formset_valid = roster_formset.is_valid()
        forms_valid = (
            form_valid
            and duty_form_valid
            and closeout_formset_valid
            and roster_formset_valid
        )

        oil_entries = []
        for closeout_form in formset:
            oil_form = getattr(closeout_form, "oil_form", None)
            if oil_form is None:
                continue
            if not oil_form.is_valid():
                forms_valid = False
            elif oil_form.cleaned_data["quantity"] is not None:
                towplane = closeout_form.oil_towplane
                # Only compare when the posted towplane choice passed field
                # validation. An invalid choice already carries its own field
                # error (and blocks the save via the formset), so stacking
                # "Save the towplane change..." on top would just confuse.
                if (
                    "towplane" in closeout_form.cleaned_data
                    and closeout_form.cleaned_data["towplane"] != towplane
                ):
                    oil_form.add_error(
                        None, "Save the towplane change before recording oil."
                    )
                    forms_valid = False
                else:
                    oil_entries.append((towplane, oil_form))

        rental_formsets = _build_rental_formsets(formset, is_post=True)

        if _rental_on:
            rental_formsets_valid = True
            for rc_formset in rental_formsets:
                if not rc_formset.is_valid():
                    rental_formsets_valid = False
            forms_valid = forms_valid and rental_formsets_valid

        if forms_valid and logsheet.finalized and _rental_on:
            # Post-finalization: only changes to rental charge rows are billing
            # corrections. Unchanged existing rows must not block operational
            # closeout edits such as tach, fuel, or notes updates.
            for rc_formset in rental_formsets:
                touched = False
                for rcf in rc_formset.forms:
                    if rcf.has_changed():
                        touched = True
                        break
                if touched:
                    # Surface the error on the rental formset so the
                    # template can display it next to the charge rows.
                    rc_formset.non_form_errors().append(
                        "Towplane rental charges require an audited billing "
                        "correction after finalization."
                    )
                    forms_valid = False
                    break

        if forms_valid:
            # Scope the transaction to this POST's writes: oil additions and
            # receipts commit or roll back together with the closeout, duty,
            # roster and rental saves. Keeping it off the view decorator
            # stops GET requests and the final template render from holding
            # a transaction open.
            with transaction.atomic():
                if oil_entries:
                    for towplane, oil_form in oil_entries:
                        oil = oil_form.cleaned_data
                        details = {
                            "towplane_id": towplane.pk,
                            "date": logsheet.log_date,
                            "quantity": oil["quantity"],
                            "unit": oil["unit"],
                            "tach_at_time": oil["tach_at_time"],
                            "note": oil["note"],
                            "entered_by_id": request.user.pk,
                        }
                        try:
                            CloseoutOilReceipt.record(oil["entry_id"], details)
                        except StaleCloseoutOilEntry:
                            oil_form.add_error(
                                None,
                                "This oil entry was already saved and has changed or been deleted. "
                                "Open Edit Closeout again to record another addition.",
                            )
                            # Discard any oil entries recorded earlier in the
                            # loop so a retry starts clean.
                            forms_valid = False
                            transaction.set_rollback(True)
                            break

                if forms_valid:
                    operator_touched_closeout_towplane_ids = set()
                    if roster_submitted:
                        for closeout_form in formset.forms:
                            if not closeout_form.instance.pk:
                                continue
                            towplane_id = closeout_form.instance.towplane_id
                            posted_closeout_tach = closeout_form.cleaned_data.get(
                                "start_tach"
                            )
                            if posted_closeout_tach != prior_closeout_start_tach.get(
                                towplane_id
                            ):
                                operator_touched_closeout_towplane_ids.add(towplane_id)
                    form.save()
                    duty_form.save()
                    formset.save()
                    if roster_submitted and operator_touched_closeout_towplane_ids:
                        touched_closeouts = TowplaneCloseout.objects.filter(
                            logsheet=logsheet,
                            towplane_id__in=operator_touched_closeout_towplane_ids,
                        )
                        for touched_closeout in touched_closeouts:
                            touched_closeout.start_tach_auto_derived_from_roster = False
                            touched_closeout.start_tach_manually_cleared = (
                                touched_closeout.start_tach is None
                            )
                            touched_closeout.tach_time = None
                            touched_closeout.save(
                                update_fields=[
                                    "start_tach_auto_derived_from_roster",
                                    "start_tach_manually_cleared",
                                    "tach_time",
                                ]
                            )
                    # Save the per-day towplane roster (towplane → pilot, start tach).
                    # Only when the client actually submitted the formset — otherwise
                    # we leave any existing roster rows untouched.
                    if roster_submitted:
                        final_roster_rows = [
                            roster_form.instance
                            for roster_form in roster_formset.forms
                            if not roster_form.cleaned_data.get("DELETE")
                            and roster_form.cleaned_data.get("towplane")
                        ]
                        with transaction.atomic():
                            LogsheetTowplane.objects.filter(logsheet=logsheet).delete()
                            for row in final_roster_rows:
                                row.pk = None
                                row.logsheet = logsheet
                                row.save()

                                towplane_closeout, _ = (
                                    TowplaneCloseout.objects.get_or_create(
                                        logsheet=logsheet,
                                        towplane=row.towplane,
                                    )
                                )
                                if towplane_closeout:
                                    prior_closeout_tach = prior_closeout_start_tach.get(
                                        row.towplane_id
                                    )
                                    # The operator explicitly edited the closeout's
                                    # start tach on this POST when the posted value
                                    # differs from the value persisted before the
                                    # save. An explicit set or an explicit clear both
                                    # must be respected, so we never overwrite them
                                    # with the roster value.
                                    operator_touched_closeout = (
                                        row.towplane_id
                                        in operator_touched_closeout_towplane_ids
                                    )
                                    if operator_touched_closeout:
                                        closeout_was_auto_derived = False
                                    elif (
                                        prior_closeout_tach is None
                                        and not towplane_closeout.start_tach_manually_cleared
                                    ):
                                        # Closeout was empty before this save and the
                                        # operator left it untouched: safe to seed it
                                        # from the roster, or clear it if the roster
                                        # value was itself cleared.
                                        closeout_was_auto_derived = True
                                    else:
                                        closeout_was_auto_derived = (
                                            towplane_closeout.start_tach_auto_derived_from_roster
                                        )
                                    if closeout_was_auto_derived:
                                        towplane_closeout.start_tach = row.start_tach
                                        towplane_closeout.start_tach_auto_derived_from_roster = (
                                            row.start_tach is not None
                                        )
                                        # Reset the derived duration unconditionally;
                                        # TowplaneCloseout.save() recomputes it only
                                        # when both readings are present, so a stale
                                        # duration does not survive a cleared reading.
                                        towplane_closeout.tach_time = None
                                        towplane_closeout.save(
                                            update_fields=[
                                                "start_tach",
                                                "start_tach_auto_derived_from_roster",
                                                "tach_time",
                                            ]
                                        )

                    if _rental_on:
                        for rc_formset in rental_formsets:
                            rc_formset.save()

                    messages.success(
                        request, "Closeout, duty crew, and towplane info updated."
                    )
                    return redirect("logsheet:manage", pk=logsheet.pk)

    else:
        form = LogsheetCloseoutForm(instance=closeout)
        duty_form = LogsheetDutyCrewForm(instance=logsheet, site_config=site_config)
        formset = formset_class(**closeout_form_kwargs)
        roster_formset = LogsheetTowplaneFormSet(
            queryset=roster_queryset,
            prefix=roster_prefix,
            form_kwargs=roster_form_kwargs,
        )

        _build_rental_formsets(formset, is_post=False)

    # Get towplanes available for manual addition (not already in closeouts)
    existing_closeout_towplanes = TowplaneCloseout.objects.filter(
        logsheet=logsheet
    ).values_list("towplane_id", flat=True)
    available_towplanes = (
        Towplane.objects.filter(is_active=True)
        .annotate(
            has_unresolved_grounding=Exists(
                MaintenanceIssue.objects.filter(
                    towplane=OuterRef("pk"), grounded=True, resolved=False
                )
            )
        )
        .filter(has_unresolved_grounding=False)
        .exclude(id__in=existing_closeout_towplanes)
    )
    for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
        available_towplanes = available_towplanes.exclude(
            n_number__iexact=virtual_n_number
        )
    available_towplanes = available_towplanes.order_by("n_number")

    # Check if towplane rentals are enabled for UI display
    config = site_config
    towplane_rental_enabled = config.allow_towplane_rental if config else False

    # Build tow pilot summary for this logsheet's flights
    # Shows tow count per pilot, per towplane, with total feet towed
    tow_pilot_summary = (
        Flight.objects.filter(logsheet=logsheet, tow_pilot__isnull=False)
        .values(
            "tow_pilot__first_name",
            "tow_pilot__last_name",
            "tow_pilot__id",
            "towplane__n_number",
        )
        .annotate(
            tow_count=Count("id"),
            total_feet=Sum("release_altitude"),
        )
        .order_by(
            Coalesce("tow_pilot__last_name", Value("")),
            Coalesce("tow_pilot__first_name", Value("")),
            "towplane__n_number",
        )
    )

    # Group by tow pilot for easier template rendering
    # Use pilot_id + name as key to prevent grouping multiple unnamed pilots together
    tow_pilots_data = {}
    for row in tow_pilot_summary:
        # Safely handle None/empty first_name or last_name
        pilot_name = " ".join(
            filter(
                None,
                [
                    (row.get("tow_pilot__first_name") or "").strip(),
                    (row.get("tow_pilot__last_name") or "").strip(),
                ],
            )
        )
        if not pilot_name:
            pilot_name = "Unknown Pilot"

        # Use pilot_id + name as unique key to prevent grouping unnamed pilots
        pilot_key = f"{row['tow_pilot__id']}:{pilot_name}"

        if pilot_key not in tow_pilots_data:
            tow_pilots_data[pilot_key] = {
                "name": pilot_name,
                "towplanes": [],
                "total_tows": 0,
                "total_feet": 0,
            }
        tow_pilots_data[pilot_key]["towplanes"].append(
            {
                "n_number": row["towplane__n_number"] or "Unknown",
                "tow_count": row["tow_count"],
                "total_feet": row["total_feet"] or 0,
            }
        )
        tow_pilots_data[pilot_key]["total_tows"] += row["tow_count"]
        tow_pilots_data[pilot_key]["total_feet"] += row["total_feet"] or 0

    oil_by_towplane = {}
    for addition in OilAddition.objects.filter(date=logsheet.log_date).order_by("pk"):
        oil_by_towplane.setdefault(addition.towplane_id, []).append(addition)
    for towform in formset:
        towform.oil_additions = oil_by_towplane.get(towform.instance.towplane_id, ())

    return render(
        request,
        "logsheet/edit_closeout_form.html",
        {
            "logsheet": logsheet,
            "form": form,
            "duty_form": duty_form,
            "formset": formset,
            "roster_formset": roster_formset,
            "gliders": Glider.objects.filter(club_owned=True, is_active=True).order_by(
                "n_number"
            ),
            "towplanes": Towplane.objects.filter(is_active=True).order_by("n_number"),
            "maintenance_issues": maintenance_issues,
            "available_towplanes": available_towplanes,
            "towplane_rental_enabled": towplane_rental_enabled,
            "tow_pilots_data": tow_pilots_data,
        },
    )


@active_member_required
def add_towplane_closeout(request, pk):
    """Add a towplane closeout manually for rental or other non-towing usage."""
    logsheet = get_object_or_404(Logsheet, pk=pk)

    from logsheet.utils.permissions import can_edit_logsheet

    if not can_edit_logsheet(request.user, logsheet):
        return HttpResponseForbidden("This logsheet is finalized and cannot be edited.")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    towplane_id = request.POST.get("towplane")
    if towplane_id:
        towplane = get_object_or_404(Towplane, pk=towplane_id, is_active=True)

        # Reject grounded towplanes before creating any records. They are
        # excluded from TowplaneCloseoutForm's choices, so a manually-added
        # grounded ID would create a closeout/roster row that cannot pass the
        # next closeout POST.
        if towplane.is_grounded:
            messages.error(
                request,
                f"{towplane.name} ({towplane.n_number}) is grounded and cannot "
                "be added to the closeout. Resolve its outstanding maintenance "
                "issue first.",
            )
            return redirect("logsheet:edit_logsheet_closeout", pk=logsheet.pk)

        # Create the towplane closeout if it doesn't exist
        closeout, created = TowplaneCloseout.objects.get_or_create(
            logsheet=logsheet, towplane=towplane
        )
        roster_row = None
        roster_created = False
        if not towplane.is_virtual:
            # Seed a roster row so the operator can adjust pilot / start_tach.
            roster_row, roster_created = LogsheetTowplane.objects.get_or_create(
                logsheet=logsheet,
                towplane=towplane,
            )

        # Prefer a manually entered roster tach over historical fallback data.
        if closeout.start_tach is None:
            roster_start_tach = roster_row.start_tach if roster_row else None
            if roster_start_tach is not None:
                closeout.start_tach = roster_start_tach
                closeout.start_tach_auto_derived_from_roster = True
                closeout.start_tach_manually_cleared = False
                closeout.tach_time = None
                closeout.save(
                    update_fields=[
                        "start_tach",
                        "start_tach_auto_derived_from_roster",
                        "start_tach_manually_cleared",
                        "tach_time",
                    ]
                )
            else:
                last_end = LogsheetTowplane.get_last_end_tach(
                    towplane, before_date=logsheet.log_date
                )
                if last_end is not None:
                    closeout.start_tach = last_end
                    closeout.start_tach_auto_derived_from_roster = False
                    closeout.start_tach_manually_cleared = False
                    closeout.tach_time = None
                    closeout.save(
                        update_fields=[
                            "start_tach",
                            "start_tach_auto_derived_from_roster",
                            "start_tach_manually_cleared",
                            "tach_time",
                        ]
                    )

        if (
            roster_created
            and roster_row is not None
            and roster_row.start_tach is None
            and closeout.start_tach is not None
        ):
            roster_row.start_tach = closeout.start_tach
            roster_row.save(update_fields=["start_tach"])

        if created:
            messages.success(
                request,
                f"Added {towplane.name} ({towplane.n_number}) to closeout form. "
                f"You can now enter rental hours and other details.",
            )
        else:
            messages.info(
                request,
                f"{towplane.name} ({towplane.n_number}) is already in the closeout form.",
            )
    else:
        messages.error(request, "Please select a towplane to add.")

    return redirect("logsheet:edit_logsheet_closeout", pk=logsheet.pk)


#################################################
# view_logsheet_closeout
#
# Purpose:
# Displays the closeout summary for a specific logsheet in a read-only format.
# Provides details on duty crew assignments, towplane closeouts, and maintenance issues.
#
# Behavior:
# - Fetches the associated LogsheetCloseout if it exists.
# - Retrieves all TowplaneCloseout records linked to the logsheet.
# - Retrieves all MaintenanceIssue records linked to the logsheet.
# - Renders a summary page showing the final state of the day's operations.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
# - pk (int): Primary key of the logsheet to view.
#
# Returns:
# - HttpResponse: Renders the closeout summary page.
#################################################


@active_member_required
def view_logsheet_closeout(request, pk):
    logsheet = get_object_or_404(Logsheet, pk=pk)
    maintenance_issues = MaintenanceIssue.objects.filter(
        logsheet=logsheet
    ).select_related("reported_by", "glider", "towplane")
    closeout = getattr(logsheet, "closeout", None)
    towplanes = (
        logsheet.towplane_closeouts.select_related("towplane", "rental_charged_to")
        .prefetch_related("rental_charges__member")
        .all()
    )

    # Check if towplane rentals are enabled for conditional display
    config = SiteConfiguration.objects.first()
    towplane_rental_enabled = config.allow_towplane_rental if config else False
    from logsheet.utils.permissions import can_edit_logsheet

    return render(
        request,
        "logsheet/view_closeout.html",
        {
            "logsheet": logsheet,
            "closeout": closeout,
            "towplanes": towplanes,
            "maintenance_issues": maintenance_issues,
            "towplane_rental_enabled": towplane_rental_enabled,
            "can_edit_closeout": can_edit_logsheet(request.user, logsheet),
        },
    )


#################################################
# add_maintenance_issue
#
# Purpose:
# Allows active members to submit a new maintenance issue during logsheet closeout.
# Issues must be associated with either a glider or a towplane.
#
# Behavior:
# - Accepts POST data from the MaintenanceIssueForm.
# - Validates the form and ensures a glider or towplane is selected.
# - Assigns the reporting member and associates the issue with the current logsheet.
# - Saves the issue and displays success or error messages.
# - Redirects back to the logsheet closeout editing page.
#
# Args:
# - request (HttpRequest): The incoming HTTP POST request containing maintenance issue data.
# - logsheet_id (int): Primary key of the logsheet to associate the issue with.
#
# Returns:
# - HttpResponseRedirect: Redirects to the edit closeout page after submission attempt.
#################################################


@require_POST
@active_member_required
def add_maintenance_issue(request, logsheet_id):
    logsheet = get_object_or_404(Logsheet, pk=logsheet_id)
    form = MaintenanceIssueForm(request.POST)

    # Support AJAX requests to avoid losing form data
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if form.is_valid():
        issue = form.save(commit=False)
        issue.reported_by = request.user
        issue.logsheet = logsheet
        issue.save()

        if is_ajax:
            return JsonResponse(
                {
                    "success": True,
                    "message": "Maintenance issue submitted successfully.",
                    "issue": {
                        "id": issue.id,
                        "glider": str(issue.glider) if issue.glider else None,
                        "towplane": str(issue.towplane) if issue.towplane else None,
                        "description": issue.description,
                        "grounded": issue.grounded,
                        "reported_by": issue.reported_by.full_display_name,
                    },
                }
            )
        messages.success(request, "Maintenance issue submitted successfully.")
    else:
        if is_ajax:
            return JsonResponse(
                {
                    "success": False,
                    "error": "Form validation failed.",
                    "errors": form.errors.get_json_data(),
                },
                status=400,
            )
        messages.error(request, "Failed to submit maintenance issue.")

    # Issue #1155: return to the page the issue was submitted from (e.g. the
    # main logsheet view) when that page is one of the two known logsheet
    # pages on this site, otherwise fall back to the main view. The closeout
    # page 403s for non-privileged members on a finalized logsheet, so it's
    # no longer a safe default. The Referer header only selects between the
    # known URLs; the redirect target is always computed here via reverse(),
    # so no untrusted value is ever passed to redirect().
    referer = request.headers.get("referer", "")
    if referer:
        parts = urlsplit(referer)
        if parts.scheme in ("http", "https") and parts.netloc == request.get_host():
            for path in (
                reverse("logsheet:manage", args=[logsheet.id]),
                reverse("logsheet:edit_logsheet_closeout", args=[logsheet.id]),
            ):
                if parts.path == path:
                    return redirect(path)
    return redirect("logsheet:manage", pk=logsheet.id)


#################################################
# add_maintenance_issue_standalone
#
# Purpose:
# Allows active members to submit a new maintenance issue from the maintenance
# issues page (not tied to a specific logsheet).
#
# Behavior:
# - Accepts POST data from the MaintenanceIssueForm.
# - Validates the form and ensures a glider or towplane is selected.
# - Assigns the reporting member (no logsheet association).
# - Saves the issue and displays success or error messages.
# - Redirects back to the maintenance issues page.
#
# Args:
# - request (HttpRequest): The incoming HTTP POST request containing maintenance issue data.
#
# Returns:
# - HttpResponseRedirect: Redirects to the maintenance issues page after submission.
#################################################


@require_POST
@active_member_required
def add_maintenance_issue_standalone(request):
    form = MaintenanceIssueForm(request.POST)

    if form.is_valid():
        issue = form.save(commit=False)
        issue.reported_by = request.user
        # No logsheet association for standalone submissions
        issue.save()
        messages.success(request, "Maintenance issue submitted successfully.")
    else:
        messages.error(
            request, "Failed to submit maintenance issue. Please check the form."
        )

    return redirect("logsheet:maintenance_issues")


#################################################
# equipment_list
#
# Purpose:
# Displays a list of active, club-owned gliders and towplanes.
# Intended for member reference during flight operations and equipment checks.
#
# Behavior:
# - Fetches all active, club-owned gliders, sorted by N-number.
# - Fetches all active, club-owned towplanes, sorted by N-number.
# - Renders the equipment list page with separate sections for gliders and towplanes.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
#
# Returns:
# - HttpResponse: Renders the equipment list page.
#################################################


@active_member_required
def equipment_list(request):
    gliders = (
        Glider.objects.filter(is_active=True, club_owned=True)
        .annotate(
            has_unresolved_grounding=Exists(
                MaintenanceIssue.objects.filter(
                    glider_id=OuterRef("pk"), grounded=True, resolved=False
                )
            )
        )
        .order_by("n_number")
    )
    towplanes = (
        Towplane.objects.filter(is_active=True, club_owned=True)
        .annotate(
            has_unresolved_grounding=Exists(
                MaintenanceIssue.objects.filter(
                    towplane_id=OuterRef("pk"), grounded=True, resolved=False
                )
            )
        )
        .order_by("n_number")
    )
    return render(
        request,
        "logsheet/equipment_list.html",
        {
            "gliders": gliders,
            "towplanes": towplanes,
        },
    )


#################################################
# maintenance_issues
#
# Purpose:
# Displays a list of all unresolved (open) maintenance issues.
# Intended for duty officers and maintenance personnel to review outstanding problems.
#
# Behavior:
# - Fetches all unresolved MaintenanceIssue records.
# - Prefetches related glider and towplane information for display efficiency.
# - Renders the maintenance issue list page.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
#
# Returns:
# - HttpResponse: Renders the maintenance issues list page.
#################################################


@active_member_required
def maintenance_issues(request):
    open_issues = MaintenanceIssue.objects.filter(resolved=False).select_related(
        "glider", "towplane"
    )
    # Get active club-owned aircraft for the "Add Issue" modal
    gliders = Glider.objects.filter(club_owned=True, is_active=True).order_by(
        "n_number"
    )
    towplanes = Towplane.objects.filter(club_owned=True, is_active=True).order_by(
        "n_number"
    )

    return render(
        request,
        "logsheet/maintenance_list.html",
        {
            "open_issues": open_issues,
            "gliders": gliders,
            "towplanes": towplanes,
        },
    )


#################################################
# maintenance_log
#
# Purpose:
# Displays a running log of all maintenance issues (both open and resolved)
# for all aircraft. This provides a historical view of all maintenance activity.
#
# Behavior:
# - Fetches all maintenance issues ordered by report_date (newest first).
# - Displays issues in a flat chronological list for all aircraft.
# - Shows both open and resolved issues with their full history.
# - Optionally filters by aircraft if specified in query params.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
#
# Returns:
# - HttpResponse: Renders the maintenance log page.
#################################################


@active_member_required
def maintenance_log(request):
    # Get filter parameters
    aircraft_type = request.GET.get("type")  # 'glider' or 'towplane'
    aircraft_id_str = request.GET.get("aircraft_id")

    # Base queryset with all issues
    issues = MaintenanceIssue.objects.select_related(
        "glider", "towplane", "reported_by", "resolved_by"
    ).order_by("-report_date", "-id")

    # Convert and apply filters if specified
    aircraft_id_int = None
    if aircraft_type == "glider" and aircraft_id_str:
        try:
            aircraft_id_int = int(aircraft_id_str)
            issues = issues.filter(glider_id=aircraft_id_int)
        except (ValueError, TypeError):
            aircraft_id_int = None  # Invalid ID, ignore filter
    elif aircraft_type == "towplane" and aircraft_id_str:
        try:
            aircraft_id_int = int(aircraft_id_str)
            issues = issues.filter(towplane_id=aircraft_id_int)
        except (ValueError, TypeError):
            aircraft_id_int = None  # Invalid ID, ignore filter

    # Get all aircraft for filter dropdowns
    gliders = Glider.objects.filter(is_active=True).order_by("n_number")
    towplanes = Towplane.objects.filter(is_active=True).order_by("n_number")

    # Calculate statistics using ORM aggregation to avoid loading all issues into memory
    stats = issues.aggregate(
        total=Count("id"),
        open_count=Count("id", filter=Q(resolved=False)),
        resolved_count=Count("id", filter=Q(resolved=True)),
        grounded=Count("id", filter=Q(resolved=False, grounded=True)),
    )

    return render(
        request,
        "logsheet/maintenance_log.html",
        {
            "issues": issues,
            "gliders": gliders,
            "towplanes": towplanes,
            "selected_type": aircraft_type,
            "selected_aircraft_id": aircraft_id_int,
            "total_issues": stats["total"],
            "open_issues_count": stats["open_count"],
            "resolved_issues_count": stats["resolved_count"],
            "grounded_count": stats["grounded"],
        },
    )


#################################################
# mark_issue_resolved
#
# Purpose:
# Allows authorized Aircraft Meisters to mark maintenance issues as resolved.
# Ensures only the assigned Meister for a glider or towplane can resolve its issues.
#
# Behavior:
# - Checks whether the logged-in member is an Aircraft Meister for the associated glider or towplane.
# - If authorized, marks the maintenance issue as resolved and clears any grounding status.
# - Displays success or error messages based on the outcome.
# - Redirects back to the maintenance issues list after completion.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
# - issue_id (int): Primary key of the MaintenanceIssue to resolve.
#
# Returns:
# - HttpResponseRedirect: Redirects to the maintenance issues list after attempting to resolve.
#################################################


@require_POST
@active_member_required
def mark_issue_resolved(request, issue_id):
    issue = get_object_or_404(MaintenanceIssue, pk=issue_id)

    if not issue.can_be_resolved_by(request.user):
        messages.error(request, "You are not authorized to resolve this issue.")
        return redirect("logsheet:maintenance_issues")

    issue.resolved = True
    issue.grounded = False  # in case it was grounded
    issue.save()

    messages.success(request, "Maintenance issue marked as resolved.")
    return redirect("logsheet:maintenance_issues")


#################################################
# resolve_maintenance_modal
#
# Purpose:
# Renders a modal window for resolving a specific maintenance issue.
# Allows members to view issue details and enter resolution notes via a popup form.
#
# Behavior:
# - Fetches the targeted MaintenanceIssue by ID.
# - Renders the maintenance_resolve_modal.html template with the issue details.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
# - issue_id (int): Primary key of the MaintenanceIssue to resolve.
#
# Returns:
# - HttpResponse: Renders the modal popup template for maintenance resolution.
#################################################


@active_member_required
def resolve_maintenance_modal(request, issue_id):
    issue = get_object_or_404(MaintenanceIssue, id=issue_id)

    return render(request, "logsheet/maintenance_resolve_modal.html", {"issue": issue})


#################################################
# resolve_maintenance_issue
#
# Purpose:
# Processes a POST request to mark a maintenance issue as resolved.
# Allows members to add optional resolution notes during the resolution process.
#
# Behavior:
# - Fetches the MaintenanceIssue by ID.
# - Verifies the user is authorized for the issue's specific aircraft.
# - Records the resolving member and the resolution date.
# - Saves resolution notes if provided, or applies a default note if none exist.
# - Marks the issue as resolved and saves the update.
# - Returns a JSON response signaling the frontend to reload.
#
# Args:
# - request (HttpRequest): The incoming HTTP POST request containing resolution notes.
# - issue_id (int): Primary key of the MaintenanceIssue to resolve.
#
# Returns:
# - JsonResponse: {"reload": True} to trigger a page or modal reload on the client side.
#################################################


@require_POST
@active_member_required
def resolve_maintenance_issue(request, issue_id):
    issue = get_object_or_404(MaintenanceIssue, id=issue_id)

    if not issue.can_be_resolved_by(request.user):
        return HttpResponseForbidden("You're not allowed to resolve this issue.")

    notes = request.POST.get("notes", "").strip()

    issue.resolved = True
    issue.resolved_by = request.user
    issue.resolved_date = timezone.now().date()
    if notes:
        issue.resolution_notes = notes
    elif not issue.resolution_notes:
        issue.resolution_notes = "Resolved via equipment page."

    issue.save()

    return JsonResponse({"reload": True})


#################################################
# maintenance_resolve_modal
#
# Purpose:
# Renders a modal window to display a maintenance issue's details for resolution.
# Used to present issue information and collect resolution notes from authorized users.
#
# Behavior:
# - Fetches the MaintenanceIssue by ID.
# - Renders the maintenance_resolve_modal.html template with the issue context.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
# - issue_id (int): Primary key of the MaintenanceIssue to resolve.
#
# Returns:
# - HttpResponse: Renders the maintenance resolution modal popup.
#################################################


@active_member_required
def maintenance_resolve_modal(request, issue_id):
    issue = get_object_or_404(MaintenanceIssue, id=issue_id)
    return render(request, "logsheet/maintenance_resolve_modal.html", {"issue": issue})


#################################################
# maintenance_mark_resolved
#
# Purpose:
# Processes a POST request to mark a maintenance issue as resolved, requiring resolution notes.
# Ensures that only authorized users can resolve the issue and enforces submission of notes.
#
# Behavior:
# - Fetches the MaintenanceIssue by ID.
# - Verifies that the user is authorized to resolve the issue using `can_be_resolved_by()`.
# - If unauthorized, returns an HTTP 403 Forbidden response.
# - Requires non-empty resolution notes; if missing, returns a 400 Bad Request JSON error.
# - Records the resolving user, date, and resolution notes.
# - Saves the issue and returns a JSON response to trigger frontend reload.
#
# Args:
# - request (HttpRequest): The incoming HTTP POST request.
# - issue_id (int): Primary key of the MaintenanceIssue to resolve.
#
# Returns:
# - JsonResponse:
#     - {"reload": True} if successfully resolved.
#     - {"error": "..."} with HTTP 400 if notes are missing.
# - HttpResponseForbidden: If the user is not authorized to resolve the issue.
#################################################


@require_POST
@active_member_required
def maintenance_mark_resolved(request, issue_id):
    issue = get_object_or_404(MaintenanceIssue, id=issue_id)

    if not issue.can_be_resolved_by(request.user):
        return HttpResponseForbidden("You're not allowed to resolve this issue.")

    resolution_notes = request.POST.get("resolution_notes", "").strip()
    if not resolution_notes:
        return JsonResponse({"error": "Resolution notes are required."}, status=400)

    issue.resolved = True
    issue.resolved_by = request.user
    issue.resolved_date = now().date()
    issue.resolution_notes = resolution_notes
    issue.save()

    return JsonResponse({"reload": True})


#################################################
# maintenance_deadlines
#
# Purpose:
# Displays a sorted list of upcoming maintenance deadlines for gliders and towplanes.
# Highlights overdue deadlines, deadlines due within 30 days, and future deadlines beyond 30 days.
#
# Behavior:
# - Fetches all MaintenanceDeadline records.
# - Sorts deadlines into three groups:
#   - Overdue (due before today)
#   - Due soon (within the next 30 days)
#   - Due later (more than 30 days out)
# - Within each group, sorts by due date ascending.
# - Renders the maintenance_deadlines.html template with the sorted deadlines.
#
# Args:
# - request (HttpRequest): The incoming HTTP request.
#
# Returns:
# - HttpResponse: Renders the maintenance deadlines list page.
#################################################


@active_member_required
def maintenance_deadlines(request):
    today = date.today()
    today_plus_30 = today + timedelta(days=30)

    all_deadlines = MaintenanceDeadline.objects.all().select_related(
        "glider", "towplane"
    )
    sorted_deadlines = sorted(
        all_deadlines,
        key=lambda d: (
            0 if d.due_date < today else 1 if (d.due_date - today).days <= 30 else 2,
            d.due_date,
        ),
    )

    # Determine which deadlines the user can update
    member = request.user
    is_webmaster = has_webmaster_compatibility_access(member)

    # Get all aircraft this member is a meister for
    meister_gliders = set()
    meister_towplanes = set()
    if not is_webmaster:
        meister_records = AircraftMeister.objects.filter(member=member).select_related(
            "glider", "towplane"
        )
        for meister in meister_records:
            if meister.glider:
                meister_gliders.add(meister.glider.id)
            if meister.towplane:
                meister_towplanes.add(meister.towplane.id)

    # Flag to show update UI (webmaster, superuser, or has any meister assignments)
    can_update_deadlines = (
        is_webmaster or bool(meister_gliders) or bool(meister_towplanes)
    )

    # Towplane oil deadlines are managed by towplane meisters or webmasters.
    towplanes = Towplane.objects.filter(is_active=True).order_by("n_number")
    can_update_oil_deadlines = is_webmaster or bool(meister_towplanes)

    # Latest recorded tach reading per towplane (issue #1224), used to prefill
    # the "Record oil change" tach-at-change input. One batched query for all
    # towplanes; null readings are ignored and the last non-null reading in
    # (log_date, logsheet_id) order wins — the same deterministic selection
    # the towplane logbook uses.
    latest_tach_by_towplane: dict[int, Decimal] = {}
    closeout_readings = (
        TowplaneCloseout.objects.filter(towplane__in=towplanes, end_tach__isnull=False)
        .order_by("towplane_id", "logsheet__log_date", "logsheet_id")
        .values("towplane_id", "end_tach")
    )
    for row in closeout_readings:
        latest_tach_by_towplane[row["towplane_id"]] = row["end_tach"]
    for tp in towplanes:
        tp.latest_tach = latest_tach_by_towplane.get(tp.id)

    return render(
        request,
        "logsheet/maintenance_deadlines.html",
        {
            "deadlines": sorted_deadlines,
            "today": today,
            "today_plus_30": today_plus_30,
            "is_webmaster": is_webmaster,
            "meister_gliders": meister_gliders,
            "meister_towplanes": meister_towplanes,
            "can_update_deadlines": can_update_deadlines,
            "towplanes": towplanes,
            "can_update_oil_deadlines": can_update_oil_deadlines,
        },
    )


#################################################
# update_maintenance_deadline
#
# Purpose:
# Allows maintenance officers (Aircraft Meisters) and webmasters to update
# the due date for maintenance deadlines via AJAX POST request.
#
# Behavior:
# - Validates that the user is either:
#   * A webmaster (member of "Webmasters" group), OR
#   * An Aircraft Meister for the specific aircraft
# - Updates the MaintenanceDeadline.due_date with the provided date
# - Returns JSON response with success/error status
#
# Args:
# - request (HttpRequest): The incoming HTTP POST request with 'due_date' parameter
# - deadline_id (int): Primary key of the MaintenanceDeadline to update
#
# Returns:
# - JsonResponse: {"success": true/false, "message": str, "new_due_date": str}
#################################################


@require_POST
@active_member_required
def update_maintenance_deadline(request, deadline_id):
    deadline = get_object_or_404(MaintenanceDeadline, pk=deadline_id)
    member = request.user

    # Check permissions: webmaster OR aircraft meister for this aircraft
    is_webmaster = has_webmaster_compatibility_access(member)

    # Validate that deadline has either glider or towplane
    if not deadline.glider and not deadline.towplane:
        return JsonResponse(
            {
                "success": False,
                "error": "Invalid deadline: no aircraft associated.",
            },
            status=400,
        )

    is_meister = False
    if deadline.glider:
        is_meister = AircraftMeister.objects.filter(
            glider=deadline.glider, member=member
        ).exists()
    if deadline.towplane and not is_meister:
        is_meister = AircraftMeister.objects.filter(
            towplane=deadline.towplane, member=member
        ).exists()

    if not (is_webmaster or is_meister):
        return JsonResponse(
            {
                "success": False,
                "error": "You are not authorized to update this deadline.",
            },
            status=403,
        )

    # Get and validate the new due date
    new_due_date_str = request.POST.get("due_date")
    if not new_due_date_str:
        return JsonResponse(
            {"success": False, "error": "Due date is required."}, status=400
        )

    try:
        new_due_date = datetime.strptime(new_due_date_str, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse(
            {"success": False, "error": "Invalid date format. Use YYYY-MM-DD."},
            status=400,
        )

    # Update the deadline
    old_due_date = deadline.due_date
    deadline.due_date = new_due_date
    deadline.save()

    aircraft_name = deadline.glider or deadline.towplane
    logger.info(
        f"Maintenance deadline updated by {member.username}: {aircraft_name} - "
        f"{deadline.description_label} changed from {old_due_date} to {new_due_date}"
    )

    return JsonResponse(
        {
            "success": True,
            "message": f"Deadline updated successfully to {new_due_date}.",
            "new_due_date": new_due_date.strftime("%Y-%m-%d"),
        }
    )


def _parse_tach_decimal(raw_value, *, quantizer, max_value, label):
    """Parse and validate a tach/decimal reading submitted by a client.

    Returns ``(value, None)`` on success or ``(None, error_message)`` on
    failure. The same rules apply on every submission path (issue #1224):
    numeric, finite (NaN/Infinity rejected), >= 0, quantized to the field's
    decimal places, and within ``max_digits``/``decimal_places`` bounds.
    """
    s = (raw_value or "").strip()
    if not s:
        return None, f"{label} is required."

    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError, TypeError):
        return None, f"Invalid {label}. Use a numeric value like 1234.5."

    # Decimal() happily parses "NaN" / "Infinity" strings; those must be rejected.
    if not value.is_finite():
        return None, f"Invalid {label}. Use a numeric value like 1234.5."

    try:
        value = value.quantize(quantizer, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None, f"Invalid {label}. Use a numeric value like 1234.5."

    if value < 0:
        return None, f"{label} must be zero or greater."

    if value > max_value:
        return None, f"Value exceeds maximum supported tach value ({max_value})."

    return value, None


def _tach_field_bounds(field_name):
    """Return (quantizer, max_value) supported by a DecimalField on Towplane."""
    field = Towplane._meta.get_field(field_name)
    quantizer = Decimal(10) ** (-field.decimal_places)
    max_value = (Decimal(10) ** (field.max_digits - field.decimal_places)) - quantizer
    return quantizer, max_value


# Explicit actions accepted by update_towplane_oil_deadline. A missing
# ``action`` field is treated as legacy "correct-due" so old clients (which
# only ever sent next_oil_change_due) keep preserving oil-change history.
OIL_DEADLINE_ACTIONS = ("record-change", "correct-due")


@require_POST
@active_member_required
def update_towplane_oil_deadline(request, towplane_id):
    towplane = get_object_or_404(
        Towplane.objects.filter(is_active=True), pk=towplane_id
    )
    member = request.user
    due_quantizer, max_supported_due = _tach_field_bounds("next_oil_change_due")

    is_webmaster = has_webmaster_compatibility_access(member)
    is_meister = AircraftMeister.objects.filter(
        towplane=towplane, member=member
    ).exists()

    if not (is_webmaster or is_meister):
        return JsonResponse(
            {
                "success": False,
                "error": "You are not authorized to update this oil deadline.",
            },
            status=403,
        )

    # Explicit action contract (issue #1224): "record-change" writes the
    # oil-change history AND the new due reading; "correct-due" (the legacy
    # behavior, also used when ``action`` is absent) writes ONLY the due
    # reading and never touches last_oil_change_* fields.
    action = (request.POST.get("action") or "correct-due").strip()
    if action not in OIL_DEADLINE_ACTIONS:
        return JsonResponse(
            {
                "success": False,
                "error": (
                    "Unknown action. Valid actions are: "
                    + ", ".join(OIL_DEADLINE_ACTIONS)
                    + "."
                ),
            },
            status=400,
        )

    # Shared validation: applies to BOTH paths, including legacy correct-due.
    new_due, due_error = _parse_tach_decimal(
        request.POST.get("next_oil_change_due"),
        quantizer=due_quantizer,
        max_value=max_supported_due,
        label="Next oil change due",
    )
    if due_error:
        return JsonResponse({"success": False, "error": due_error}, status=400)

    if action == "record-change":
        return _record_towplane_oil_change(request, towplane, member, new_due)

    # --- Legacy path: correct the next-due tach only; history untouched ---
    old_due = towplane.next_oil_change_due
    towplane.next_oil_change_due = new_due
    towplane.save(update_fields=["next_oil_change_due"])

    logger.info(
        "Towplane oil deadline updated (correct-due) by %s: %s changed from %s to %s",
        member.username,
        towplane,
        old_due,
        new_due,
    )

    formatted_due = f"{new_due:.1f}"

    return JsonResponse(
        {
            "success": True,
            "message": f"Oil deadline updated successfully to {formatted_due}.",
            "new_due": formatted_due,
        }
    )


def _record_towplane_oil_change(request, towplane, member, new_due):
    """Handle the explicit ``record-change`` action of update_towplane_oil_deadline.

    Writes last_oil_change_date, last_oil_change_tach and next_oil_change_due
    together in one save. Rejects future dates, a due reading below the
    tach-at-change, and any date older than the already-recorded change
    (which would displace newer maintenance history).
    """
    tach_quantizer, max_supported_tach = _tach_field_bounds("last_oil_change_tach")

    date_str = (request.POST.get("last_oil_change_date") or "").strip()
    if not date_str:
        return JsonResponse(
            {
                "success": False,
                "error": "Oil change date is required to record an oil change.",
            },
            status=400,
        )
    try:
        change_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse(
            {
                "success": False,
                "error": "Invalid date format. Use YYYY-MM-DD.",
            },
            status=400,
        )

    if change_date > timezone.localdate():
        return JsonResponse(
            {
                "success": False,
                "error": "Oil change date cannot be in the future.",
            },
            status=400,
        )

    change_tach, tach_error = _parse_tach_decimal(
        request.POST.get("last_oil_change_tach"),
        quantizer=tach_quantizer,
        max_value=max_supported_tach,
        label="Tach at oil change",
    )
    if tach_error:
        return JsonResponse({"success": False, "error": tach_error}, status=400)

    if new_due < change_tach:
        return JsonResponse(
            {
                "success": False,
                "error": (
                    "Next oil change due cannot be less than the tach at oil "
                    f"change ({change_tach:.1f})."
                ),
            },
            status=400,
        )

    # Never displace newer maintenance history with an older entry.
    existing_change_date = towplane.last_oil_change_date
    if existing_change_date is not None and change_date < existing_change_date:
        return JsonResponse(
            {
                "success": False,
                "error": (
                    "Entering an older oil change would replace the more "
                    f"recent change recorded on {existing_change_date.isoformat()}. "
                    "Record the newer change instead, or correct its details "
                    "using the same or a later date."
                ),
            },
            status=400,
        )

    old_date = towplane.last_oil_change_date
    old_tach = towplane.last_oil_change_tach
    old_due = towplane.next_oil_change_due

    towplane.last_oil_change_date = change_date
    towplane.last_oil_change_tach = change_tach
    towplane.next_oil_change_due = new_due
    towplane.save(
        update_fields=[
            "last_oil_change_date",
            "last_oil_change_tach",
            "next_oil_change_due",
        ]
    )

    logger.info(
        "Towplane oil change recorded (record-change) by %s: %s date %s -> %s, "
        "tach at change %s -> %s, next due %s -> %s",
        member.username,
        towplane,
        old_date,
        change_date,
        old_tach,
        change_tach,
        old_due,
        new_due,
    )

    formatted_due = f"{new_due:.1f}"

    return JsonResponse(
        {
            "success": True,
            "message": (
                f"Oil change recorded for {change_date.isoformat()} and next "
                f"oil change due updated to {formatted_due}."
            ),
            "new_due": formatted_due,
            "change_date": change_date.isoformat(),
            "change_tach": f"{change_tach:.1f}",
        }
    )


def _parse_oil_quantity(raw_value):
    """Parse and validate an oil top-up quantity.

    Returns ``(value, None)`` on success or ``(None, error_message)`` on
    failure. Must be finite, greater than zero AFTER quantizing to 1dp
    (quantities that round to zero, e.g. 0.04, are rejected), and within
    the OilAddition.quantity DecimalField bounds.
    """
    s = (raw_value or "").strip()
    if not s:
        return None, "Quantity is required."

    try:
        value = Decimal(s)
    except (InvalidOperation, ValueError, TypeError):
        return None, "Invalid quantity. Use a numeric value like 6.0."

    # Decimal() happily parses "NaN" / "Infinity" strings; those must be rejected.
    if not value.is_finite():
        return None, "Invalid quantity. Use a numeric value like 6.0."

    try:
        value = value.quantize(OIL_ADDITION_QUANTUM, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None, "Invalid quantity. Use a numeric value like 6.0."

    if value <= 0:
        return None, "Quantity must be greater than zero."

    if value > OIL_ADDITION_MAX_QUANTITY:
        return None, (
            f"Quantity exceeds maximum supported value "
            f"({OIL_ADDITION_MAX_QUANTITY})."
        )

    return value, None


def _can_manage_oil_addition(member, towplane):
    """Webmasters and the towplane's aircraft meister may edit/delete top-ups."""
    if has_webmaster_compatibility_access(member):
        return True
    return AircraftMeister.objects.filter(towplane=towplane, member=member).exists()


def _parse_oil_addition_fields(request, *, tach_label="Tach reading"):
    """Validate the shared oil-addition form fields.

    Returns a dict of fields ready to build/update an OilAddition, or an
    error message string. Never trust the client.
    """
    date_str = (request.POST.get("date") or "").strip()
    if not date_str:
        return "Date is required."
    try:
        addition_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return "Invalid date format. Use YYYY-MM-DD."

    if addition_date > timezone.localdate():
        return "Oil addition date cannot be in the future."

    quantity, quantity_error = _parse_oil_quantity(request.POST.get("quantity"))
    if quantity_error:
        return quantity_error

    unit = (request.POST.get("unit") or "").strip()
    valid_units = {value for value, _ in OilUnit.choices}
    if unit not in valid_units:
        return "Invalid unit. Choose US quarts or Liters."

    tach_raw = (request.POST.get("tach_at_time") or "").strip()
    tach_at_time = None
    if tach_raw:
        tach_quantizer, max_supported_tach = _tach_field_bounds("last_oil_change_tach")
        tach_at_time, tach_error = _parse_tach_decimal(
            tach_raw,
            quantizer=tach_quantizer,
            max_value=max_supported_tach,
            label=tach_label,
        )
        if tach_error:
            return tach_error

    note = (request.POST.get("note") or "").strip()
    if len(note) > 500:
        return "Note cannot exceed 500 characters."

    return {
        "date": addition_date,
        "quantity": quantity,
        "unit": unit,
        "tach_at_time": tach_at_time,
        "note": note,
    }


def _oil_addition_payload(addition):
    """Serialize an OilAddition for the JSON endpoints."""
    return {
        "id": addition.id,
        "date": addition.date.isoformat(),
        "quantity": f"{addition.quantity:.1f}",
        "unit": addition.unit,
        "tach_at_time": (
            f"{addition.tach_at_time:.1f}"
            if addition.tach_at_time is not None
            else None
        ),
        "note": addition.note,
        "entered_by": (
            addition.entered_by.get_full_name() or addition.entered_by.username
            if addition.entered_by
            else None
        ),
        "updated_by": (
            addition.updated_by.get_full_name() or addition.updated_by.username
            if addition.updated_by
            else None
        ),
    }


@require_POST
@active_member_required
def add_towplane_oil_addition(request, towplane_id):
    """Record an oil top-up. Any active member may add (issue #1224)."""
    towplane = get_object_or_404(
        Towplane.objects.filter(is_active=True), pk=towplane_id
    )
    member = request.user

    fields = _parse_oil_addition_fields(request)
    if isinstance(fields, str):
        return JsonResponse({"success": False, "error": fields}, status=400)

    addition = OilAddition.objects.create(
        towplane=towplane,
        entered_by=member,
        **fields,
    )

    logger.info(
        "Oil addition recorded by %s: %s %s %s on %s (tach %s)",
        member.username,
        addition.quantity,
        addition.get_unit_display(),
        towplane,
        addition.date,
        addition.tach_at_time,
    )

    return JsonResponse(
        {
            "success": True,
            "message": "Oil addition recorded.",
            "addition": _oil_addition_payload(addition),
        }
    )


def _get_editable_oil_addition(request, addition_id):
    """Fetch an OilAddition and verify webmaster/meister authz.

    Returns the addition, or a 403 JsonResponse when the member may not
    edit oil additions for its towplane.
    """
    addition = get_object_or_404(
        OilAddition.objects.select_related("towplane"), pk=addition_id
    )
    if not _can_manage_oil_addition(request.user, addition.towplane):
        return JsonResponse(
            {
                "success": False,
                "error": (
                    "You are not authorized to edit oil additions for this towplane."
                ),
            },
            status=403,
        )
    return addition


@require_POST
@active_member_required
def update_towplane_oil_addition(request, addition_id):
    """Correct an oil top-up. Webmaster/meister only; keeps entered_by."""
    addition = _get_editable_oil_addition(request, addition_id)
    if isinstance(addition, JsonResponse):
        return addition
    member = request.user

    fields = _parse_oil_addition_fields(request)
    if isinstance(fields, str):
        return JsonResponse({"success": False, "error": fields}, status=400)

    old = (
        addition.date,
        addition.quantity,
        addition.unit,
        addition.tach_at_time,
        addition.note,
    )

    for field_name, value in fields.items():
        setattr(addition, field_name, value)
    addition.updated_by = member
    addition.save()

    logger.info(
        "Oil addition %s updated by %s: %s %s %s on %s (tach %s) -> "
        "%s %s %s on %s (tach %s)",
        addition.pk,
        member.username,
        old[1],
        old[2],
        addition.towplane,
        old[0],
        old[3],
        addition.quantity,
        addition.unit,
        addition.towplane,
        addition.date,
        addition.tach_at_time,
    )

    return JsonResponse(
        {
            "success": True,
            "message": "Oil addition updated.",
            "addition": _oil_addition_payload(addition),
        }
    )


@require_POST
@active_member_required
def delete_towplane_oil_addition(request, addition_id):
    """Delete an oil top-up. Webmaster/meister only; hard delete + audit log."""
    addition = _get_editable_oil_addition(request, addition_id)
    if isinstance(addition, JsonResponse):
        return addition
    member = request.user

    payload = _oil_addition_payload(addition)
    logger.info(
        "Oil addition %s deleted by %s: %s %s %s on %s (tach %s, note %r)",
        addition.pk,
        member.username,
        payload["quantity"],
        payload["unit"],
        addition.towplane,
        payload["date"],
        payload["tach_at_time"],
        payload["note"],
    )
    addition.delete()

    return JsonResponse(
        {
            "success": True,
            "message": "Oil addition deleted.",
            "deleted_id": addition.pk,
        }
    )


def _td_to_hours(td: timedelta | None) -> float:
    if not td:
        return 0.0
    # keep 2dp; template can round to 1
    return round(td.total_seconds() / 3600.0, 2)


def _daily_flight_rollup(
    queryset, date_field="logsheet__log_date", issues_by_day=None, deadlines_by_day=None
):
    """
    Return rows: day, logsheet_pk, flights, day_time, cum_time, plus
    pre-attached issues/deadlines and decimal-hour fields for display.
    """
    issues_by_day = issues_by_day or {}
    deadlines_by_day = deadlines_by_day or {}

    daily_qs = (
        queryset.values(day=F(date_field), logsheet_pk=F("logsheet_id"))
        .annotate(
            flights=Count("id"),
            day_time=Sum("duration", default=timedelta(0)),
        )
        .order_by("day", "logsheet_pk")
    )

    rows = list(daily_qs)

    # Collect all days with issues or deadlines, even if no flights
    extra_days = set(issues_by_day.keys()) | set(deadlines_by_day.keys())
    days_in_rows = set(r["day"] for r in rows)
    for day in extra_days - days_in_rows:
        rows.append(
            {
                "day": day,
                "logsheet_pk": None,
                "flights": 0,
                "day_time": timedelta(0),
                "cum_time": timedelta(0),
                "issues": issues_by_day.get(day, []),
                "deadlines": deadlines_by_day.get(day, []),
                "day_hours": 0.0,
                "cum_hours": 0.0,
            }
        )

    # Sort rows by day (and logsheet_pk for stability)
    rows.sort(key=lambda r: (r["day"], r["logsheet_pk"] or 0))

    # Running total + attach events + decimal hours
    today = timezone.localdate()
    running = timedelta(0)
    for r in rows:
        running += r["day_time"] or timedelta(0)
        r["cum_time"] = running
        r["issues"] = issues_by_day.get(r["day"], [])
        r["deadlines"] = deadlines_by_day.get(r["day"], [])
        r["day_hours"] = _td_to_hours(r["day_time"])
        r["cum_hours"] = _td_to_hours(r["cum_time"])
        # Future-dated rows (e.g. scheduled inspection deadlines) get visually
        # distinct styling; the club-local date decides, so "today" is normal.
        r["is_future_row"] = r["day"] > today

    # Mark year anchors and collect navigation list
    year_seen: set[int] = set()
    year_nav: list[dict] = []
    for r in rows:
        if isinstance(r["day"], date):
            y = r["day"].year
        else:
            y = r["day"].year  # if already a date

        if y not in year_seen:
            year_seen.add(y)
            r["year_anchor"] = f"y{y}"  # e.g., "y2025"
            year_nav.append({"year": y, "anchor": r["year_anchor"]})
        else:
            r["year_anchor"] = None

    return rows, sorted(year_nav, key=lambda x: x["year"], reverse=True)


def _issues_by_day_for_glider(glider):
    # Issues by report_date
    qs_report = (
        MaintenanceIssue.objects.filter(glider=glider)
        .values(
            "report_date",
            "id",
            "description",
            "resolved",
            "grounded",
            "resolved_date",
            "report_date",
        )
        .order_by("report_date", "id")
    )
    # Issues by resolved_date (for issues resolved on non-flight days)
    qs_resolved = (
        MaintenanceIssue.objects.filter(glider=glider, resolved=True)
        .exclude(resolved_date__isnull=True)
        .values(
            "resolved_date",
            "id",
            "description",
            "resolved",
            "grounded",
            "resolved_date",
            "report_date",
        )
        .order_by("resolved_date", "id")
    )
    bucket = {}
    for it in qs_report:
        it = dict(it)
        it["event_type"] = "reported"
        bucket.setdefault(it["report_date"], []).append(it)
    for it in qs_resolved:
        it = dict(it)
        it["event_type"] = "resolved"
        # Only add if not already present for this day (avoid double-listing if resolved same day as reported)
        if it["resolved_date"] != it["report_date"]:
            bucket.setdefault(it["resolved_date"], []).append(it)
    return bucket


def _deadlines_by_day_for_glider(glider):
    today = timezone.localdate()
    qs = (
        MaintenanceDeadline.objects.filter(glider=glider)
        .annotate(day=TruncDate("due_date"))
        .values("day", "id", "description", "due_date")
        .order_by("day", "id")
    )
    bucket = {}
    for dl in qs:
        dl = dict(dl)
        dl["is_future"] = dl["day"] > today
        bucket.setdefault(dl["day"], []).append(dl)
    return bucket


def glider_logbook(request, pk: int):
    glider = get_object_or_404(Glider, pk=pk)

    flights = (
        Flight.objects.select_related("logsheet")
        .filter(glider=glider)
        .order_by("-logsheet__log_date", "-logsheet_id")
    )

    issues_by_day = _issues_by_day_for_glider(glider)
    deadlines_by_day = _deadlines_by_day_for_glider(glider)

    daily, year_nav = _daily_flight_rollup(
        flights,
        date_field="logsheet__log_date",
        issues_by_day=issues_by_day,
        deadlines_by_day=deadlines_by_day,
    )

    # Add initial_hours to every day's cumulative hours
    if daily and hasattr(glider, "initial_hours"):
        for r in daily:
            r["cum_hours"] = round(
                float(r["cum_hours"]) + float(glider.initial_hours), 1
            )
    # Ensure the template's shared column uses a consistent key: glider_tows
    # For glider logbooks the rollup rows use 'flights' while the shared
    # equipment_logbook template expects 'glider_tows' (used by towplane code).
    # Populate 'glider_tows' from 'flights' so the column renders correctly.
    for r in daily:
        if "glider_tows" not in r:
            r["glider_tows"] = r.get("flights", 0)
    context = {
        "object": glider,
        "object_type": "glider",
        "daily": daily,
        "year_nav": year_nav,  # for bookmarks
    }
    return render(request, "logsheet/equipment_logbook.html", context)


def _issues_by_day_for_towplane(towplane):
    """
    Get maintenance issues by day for a towplane.

    Returns issues indexed by both report_date and resolved_date (if different),
    so issues show up when created AND when resolved.
    """
    # Issues by report_date
    qs_report = (
        MaintenanceIssue.objects.filter(towplane=towplane)
        .values(
            "report_date",
            "id",
            "description",
            "resolved",
            "grounded",
            "resolved_date",
        )
        .order_by("report_date", "id")
    )
    # Issues by resolved_date (for issues resolved on non-flight days)
    qs_resolved = (
        MaintenanceIssue.objects.filter(towplane=towplane, resolved=True)
        .exclude(resolved_date__isnull=True)
        .values(
            "resolved_date",
            "id",
            "description",
            "resolved",
            "grounded",
            "report_date",
        )
        .order_by("resolved_date", "id")
    )
    bucket = {}
    for it in qs_report:
        it = dict(it)
        it["event_type"] = "reported"
        bucket.setdefault(it["report_date"], []).append(it)
    for it in qs_resolved:
        it = dict(it)
        it["event_type"] = "resolved"
        # Only add if resolved on a different day than reported (avoid double-listing)
        if it["resolved_date"] != it["report_date"]:
            bucket.setdefault(it["resolved_date"], []).append(it)
    return bucket


def _deadlines_by_day_for_towplane(towplane):
    """Get maintenance deadlines by due_date for a towplane."""
    today = timezone.localdate()
    qs = (
        MaintenanceDeadline.objects.filter(towplane=towplane)
        .values("due_date", "id", "description")
        .order_by("due_date", "id")
    )
    bucket = {}
    for dl in qs:
        dl = dict(dl)
        day = dl["due_date"]
        dl["is_future"] = day > today
        bucket.setdefault(day, []).append(dl)
    return bucket


def _oil_additions_by_day_for_towplane(towplane):
    """Bucket oil top-ups by date for a towplane.

    Mirrors ``_issues_by_day_for_towplane``: one query for the whole
    logbook, bucketed so the template can render each day's additions in
    the Events column.
    """
    qs = (
        OilAddition.objects.filter(towplane=towplane)
        .select_related("entered_by", "updated_by")
        .order_by("date", "id")
    )
    bucket = {}
    for addition in qs:
        bucket.setdefault(addition.date, []).append(addition)
    return bucket


# Oil top-up totals period options (issue #1224), in UI order.
OIL_PERIOD_CHOICES = (
    ("since-change", "Since last oil change"),
    ("year", "This year"),
    ("all", "All time"),
    ("range", "Custom range"),
)

_OIL_PERIOD_VALUES = {value for value, _ in OIL_PERIOD_CHOICES}


def _resolve_oil_period_filter(towplane, params):
    """Resolve and validate the ``oil_period`` GET filter for oil totals.

    Returns ``(period, date_from, date_to, error)`` where the date bounds are
    set only for a valid ``range`` period. Invalid input never silently
    reinterprets data: a visible ``error`` accompanies the fallback to the
    default period. ``range`` boundaries are inclusive of both days.
    """
    today = timezone.localdate()
    change_date = towplane.last_oil_change_date
    default_period = "since-change" if change_date else "year"

    period = (params.get("oil_period") or "").strip()
    if period not in _OIL_PERIOD_VALUES:
        # Missing or unrecognized value → default period.
        period = default_period

    error = None

    if period == "since-change" and change_date is None:
        # Hand-crafted URL: refuse server-side what the UI hides.
        error = "Last oil-change date not recorded — showing this year instead."
        period = "year"

    date_from = None
    date_to = None
    if period == "range":
        for key in ("from", "to"):
            raw = (params.get(key) or "").strip()
            try:
                parsed = datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                parsed = None
            if key == "from":
                date_from = parsed
            else:
                date_to = parsed

        if date_from is None or date_to is None:
            error = (
                "Custom range needs valid start and end dates (YYYY-MM-DD) — "
                "showing the default period instead."
            )
            period = default_period
        elif date_from > date_to:
            error = (
                "Custom range start date is after the end date — "
                "showing the default period instead."
            )
            period = default_period
        elif date_to > today:
            error = (
                "Custom range cannot include future dates — "
                "showing the default period instead."
            )
            period = default_period

    return period, date_from, date_to, error


def towplane_logbook(request, pk: int):
    """
    Display the logbook for a towplane.

    Performance optimized: Uses batch queries instead of per-day queries.
    For a towplane with 10+ years of data (potentially thousands of days),
    this reduces query count from O(days) to O(1) for major data fetches.
    """
    towplane = get_object_or_404(Towplane, pk=pk)

    # Get TowplaneCloseout records for this towplane, grouped by day
    closeouts = (
        TowplaneCloseout.objects.filter(towplane=towplane)
        .select_related("logsheet")
        .order_by("logsheet__log_date", "logsheet_id")
    )

    # OPTIMIZATION: Pre-fetch ALL flights for this towplane in a single query
    # instead of querying per-day (N+1 fix)
    all_flights = Flight.objects.filter(towplane=towplane).values(
        "logsheet__log_date", "tow_pilot", "guest_towpilot_name", "legacy_towpilot_name"
    )

    # Build per-day flight data: count and tow pilot IDs/names
    flights_by_day = {}  # day -> {"count": int, "towpilots": set}
    all_towpilot_ids = set()
    for f in all_flights:
        day = f["logsheet__log_date"]
        if day not in flights_by_day:
            flights_by_day[day] = {"count": 0, "towpilots": set()}
        flights_by_day[day]["count"] += 1

        if f["tow_pilot"]:
            flights_by_day[day]["towpilots"].add(f["tow_pilot"])
            all_towpilot_ids.add(f["tow_pilot"])
        elif f["guest_towpilot_name"]:
            flights_by_day[day]["towpilots"].add(f["guest_towpilot_name"])
        elif f["legacy_towpilot_name"]:
            flights_by_day[day]["towpilots"].add(f["legacy_towpilot_name"])

    # OPTIMIZATION: Pre-fetch ALL member names in a single query
    id_to_name = {}
    if all_towpilot_ids:
        for m in Member.objects.filter(id__in=all_towpilot_ids).only(
            "id", "first_name", "last_name", "username"
        ):
            id_to_name[m.id] = m.get_full_name() or m.username

    # OPTIMIZATION: Pre-fetch ALL issues, deadlines and oil additions once
    # (instead of re-querying per day)
    issues_by_day = _issues_by_day_for_towplane(towplane)
    deadlines_by_day = _deadlines_by_day_for_towplane(towplane)
    oil_by_day = _oil_additions_by_day_for_towplane(towplane)

    # Group closeouts by day
    # Note: When multiple closeouts exist for the same day (e.g., from different
    # logsheets), we use the first logsheet's PK encountered. The closeouts are
    # ordered by log_date and logsheet_id, so this is deterministic.
    def _elapsed_tach_hours(closeout):
        if closeout.tach_time is not None:
            return max(float(closeout.tach_time), 0.0)
        if closeout.start_tach is not None and closeout.end_tach is not None:
            return max(float(closeout.end_tach - closeout.start_tach), 0.0)
        return 0.0

    daily_data = {}
    for c in closeouts:
        day = c.logsheet.log_date
        flight_info = flights_by_day.get(day, {"count": 0, "towpilots": set()})
        tow_count = flight_info["count"]
        elapsed_tach = _elapsed_tach_hours(c)

        if day not in daily_data:
            # Convert tow pilot IDs to names (only when creating new day entry)
            towpilot_names = []
            for ref in flight_info["towpilots"]:
                if isinstance(ref, int) and ref in id_to_name:
                    towpilot_names.append(id_to_name[ref])
                elif isinstance(ref, int):
                    # Orphaned member ID - member was deleted
                    towpilot_names.append(f"[Member ID {ref}]")
                else:
                    towpilot_names.append(ref)

            daily_data[day] = {
                "day": day,
                "logsheet_pk": c.logsheet.pk,
                "day_hours": elapsed_tach,
                "cum_hours": float(c.end_tach) if c.end_tach is not None else None,
                "glider_tows": tow_count,
                "towpilots": towpilot_names,
                "issues": issues_by_day.get(day, []),
                "deadlines": deadlines_by_day.get(day, []),
                "oil": oil_by_day.get(day, []),
                "deadline_only": False,
            }
        else:
            daily_data[day]["day_hours"] += elapsed_tach
            # Only update cumulative hours when this closeout has a non-null end_tach.
            # This prevents later closeouts without an end_tach from overwriting a
            # previously recorded tach reading for the same day.
            if c.end_tach is not None:
                daily_data[day]["cum_hours"] = float(c.end_tach)
            # glider_tows is already set from flights_by_day

    # Issue #537: Add rows for days with maintenance issues/deadlines/oil
    # additions but no closeouts. This ensures maintenance events are visible
    # even when the towplane wasn't used.
    # Issue #1224: only issue-only rows carry forward the last known tach
    # reading; deadline-only and oil-only rows show "—" (None values) instead
    # of zeros or a carried-forward tach that was never actually flown.
    extra_days = (
        set(issues_by_day.keys())
        | set(deadlines_by_day.keys())
        | set(oil_by_day.keys())
    )
    days_in_data = set(daily_data.keys())
    # Exclude days that have flights but no closeout (incomplete logsheets) from synthetic rows
    days_with_flights = set(flights_by_day.keys())
    remaining_days = sorted(extra_days - days_in_data - days_with_flights)
    closeout_timeline = [(c.logsheet.log_date, c.end_tach) for c in closeouts]
    last_tach = None
    timeline_index = 0
    num_closeouts = len(closeout_timeline)

    for day in remaining_days:
        # Advance through closeouts up to and including this day, updating last_tach
        while (
            timeline_index < num_closeouts
            and closeout_timeline[timeline_index][0] <= day
        ):
            _, end_tach = closeout_timeline[timeline_index]
            if end_tach is not None:
                last_tach = float(end_tach)
            timeline_index += 1

        has_issues = bool(issues_by_day.get(day))
        if has_issues:
            # Issue-only day: keep the historical carry-forward behavior.
            daily_data[day] = {
                "day": day,
                "logsheet_pk": None,
                "day_hours": 0.0,
                "cum_hours": last_tach,
                "glider_tows": 0,
                "towpilots": [],
                "issues": issues_by_day.get(day, []),
                "deadlines": deadlines_by_day.get(day, []),
                "oil": oil_by_day.get(day, []),
                "deadline_only": False,
            }
        else:
            # Deadline-only or oil-only day: no flight values at all.
            daily_data[day] = {
                "day": day,
                "logsheet_pk": None,
                "day_hours": None,
                "cum_hours": None,
                "glider_tows": None,
                "towpilots": [],
                "issues": [],
                "deadlines": deadlines_by_day.get(day, []),
                "oil": oil_by_day.get(day, []),
                "deadline_only": True,
            }

    # Sort days and build final list
    daily = [daily_data[day] for day in sorted(daily_data.keys())]

    # Issue #1224: flag future-dated rows using the club's local date
    # (today = normal styling).
    club_today = timezone.localdate()
    for row in daily:
        row["is_future_row"] = row["day"] > club_today

    # Year navigation anchors
    year_seen = set()
    year_nav = []
    for row in daily:
        y = row["day"].year
        if y not in year_seen:
            year_seen.add(y)
            row["year_anchor"] = f"y{y}"
            year_nav.append({"year": y, "anchor": row["year_anchor"]})
        else:
            row["year_anchor"] = None

    # Issue #1224 Part A: oil-status summary. Computed from current data
    # (not the row list). current_tach reuses the closeout iteration above —
    # same deterministic (log_date, logsheet_id) ordering, null readings
    # ignored, last non-null end_tach wins.
    current_tach = None
    for c in closeouts:
        if c.end_tach is not None:
            current_tach = c.end_tach

    due = towplane.next_oil_change_due
    hours_remaining = None
    status = "no-data"
    if due is not None and current_tach is not None:
        hours_remaining = due - current_tach
        if hours_remaining < 0:
            status = "overdue"
        elif hours_remaining == 0:
            status = "due"
        elif hours_remaining <= MAINTENANCE_WARNING_HOURS:
            status = "warning"
        else:
            status = "ok"

    oil_summary = {
        "last_oil_change_date": towplane.last_oil_change_date,
        "last_oil_change_tach": towplane.last_oil_change_tach,
        "next_oil_change_due": due,
        "current_tach": current_tach,
        "hours_remaining": hours_remaining,
        "status": status,
        # Magnitude of the overdue amount, for the "Overdue by X.X hours"
        # wording (hours_remaining itself stays negative).
        "hours_overdue": (
            -hours_remaining
            if status == "overdue" and hours_remaining is not None
            else None
        ),
        "warning_threshold_hours": MAINTENANCE_WARNING_HOURS,
    }

    # Issue #1224 Part C: oil top-up totals with a period filter. The filter
    # governs the totals section only; the Events column always shows every
    # addition for its row's date.
    oil_period, oil_from, oil_to, oil_period_error = _resolve_oil_period_filter(
        towplane, request.GET
    )
    totals_query = OilAddition.objects.filter(towplane=towplane)
    if oil_period == "since-change":
        totals_query = totals_query.filter(date__gte=towplane.last_oil_change_date)
    elif oil_period == "year":
        totals_query = totals_query.filter(date__year=club_today.year)
    elif oil_period == "range":
        totals_query = totals_query.filter(date__gte=oil_from, date__lte=oil_to)

    # Totals are per unit — never summed across units.
    unit_labels = dict(OilUnit.choices)
    if oil_period == "since-change":
        period_heading = "Added since last oil change"
    elif oil_period == "year":
        period_heading = f"Added in {club_today.year}"
    elif oil_period == "range":
        period_heading = f"Added {oil_from:%Y-%m-%d} to {oil_to:%Y-%m-%d}"
    else:
        period_heading = "Added all time"
    oil_totals = {
        "period": oil_period,
        "from": oil_from,
        "to": oil_to,
        "heading": period_heading,
        "error": oil_period_error,
        # Additions dated ON the change date are included (inclusive lower
        # bound); their order relative to the change is unknowable.
        "same_day_note": oil_period == "since-change",
        "totals": [
            {
                "unit": row["unit"],
                "label": unit_labels.get(row["unit"], row["unit"]),
                "total": f"{row['total']:.1f}",
                "count": row["count"],
            }
            for row in totals_query.values("unit")
            .annotate(total=Sum("quantity"), count=Count("id"))
            .order_by("unit")
        ],
        "period_options": [
            {
                "value": value,
                "label": label,
                # Without a recorded change date, since-change is unavailable.
                "disabled": value == "since-change"
                and towplane.last_oil_change_date is None,
            }
            for value, label in OIL_PERIOD_CHOICES
        ],
    }

    # Issue #1224 Part C2: any ACTIVE member may add top-ups; only webmasters
    # and this towplane's aircraft meister may edit/delete. Mirror the
    # @active_member_required guard on those endpoints, including its kiosk
    # bypass (Issue #486), so the UI never hides controls the endpoints
    # would accept.
    is_authenticated = request.user.is_authenticated
    may_record_oil = is_authenticated and (
        is_kiosk_session(request) or is_active_member(request.user)
    )
    can_add_oil = bool(may_record_oil)
    can_manage_oil = bool(
        may_record_oil and _can_manage_oil_addition(request.user, towplane)
    )

    context = {
        "object": towplane,
        "object_type": "towplane",
        "daily": daily,
        "year_nav": sorted(year_nav, key=lambda x: x["year"], reverse=True),
        "oil_summary": oil_summary,
        "oil_totals": oil_totals,
        "can_add_oil": can_add_oil,
        "can_manage_oil": can_manage_oil,
        "club_today_iso": club_today.isoformat(),
        "oil_units": OilUnit.choices,
    }
    return render(request, "logsheet/equipment_logbook.html", context)
