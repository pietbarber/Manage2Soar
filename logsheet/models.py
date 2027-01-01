"""Models for flight operations: logsheets, flights, aircraft and upkeep.

A ``Logsheet`` is one day of flying at one airfield. ``Flight`` rows, the
closeout models, the day's towplane roster, payment rows, member charges and
the revision log all point at it. The other models cover the aircraft and
airfields, tow charge schemes, maintenance (issues, deadlines, meisters, oil
additions), commercial ride tickets, flight split requests, and the outbox
rows that the cron commands in ``logsheet.management.commands`` work through.

``Flight`` calculates tow, rental and instruction costs in properties, from
the tow charge schemes, glider rates and ``siteconfig`` billing rules as
they stand at the time. The ``*_actual`` fields are stored amounts;
``logsheet.services`` fills in the empty ones at finalization. This module
does not post to ``billing``.

Several ``save`` overrides do more than store the row. In particular, a
``Logsheet`` save that takes ``finalized`` from false to true creates
maintenance issues for oil changes and 100-hour inspections that are close
or overdue, and in-app notifications for aircraft meisters. Saving a
``Flight`` or a ``MaintenanceIssue`` also runs the receivers in
``logsheet.signals``. Queryset ``update`` and ``bulk_create`` skip both the
``save`` overrides and those receivers.
"""

# from .models import Towplane, Airfield  # Adjust import paths as needed
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Length
from django.utils import timezone
from tinymce.models import HTMLField

from logsheet.stats_storage import StatsDumpStorage, stats_dump_upload_to
from members.models import Member
from utils.upload_entropy import (
    upload_airfield_photo,
    upload_glider_photo,
    upload_glider_photo_medium,
    upload_glider_photo_small,
    upload_towplane_photo,
    upload_towplane_photo_medium,
    upload_towplane_photo_small,
)

# Hours remaining before an oil change / 100-hour inspection at which a
# maintenance warning issue is raised automatically (see ``Logsheet.save``
# and the towplane oil-status summary in the logbook views).
MAINTENANCE_WARNING_HOURS = 10


####################################################
# Flight model
####################################################
class Flight(models.Model):
    """A single glider flight recorded on a ``Logsheet``.

    Besides who flew what and when, it carries the pricing logic for the
    flight.

    ``duration`` is derived: ``save()`` recomputes it from ``launch_time`` and
    ``landing_time`` and clears it when either is missing. A landing time
    less than 16 hours earlier on the clock than the launch time is treated
    as a landing after midnight; a larger gap is taken as bad data and the
    duration is cleared. ``computed_duration`` returns the stored value and
    otherwise recomputes from the two times (wrapping past midnight, ignoring
    results over 12 hours). That includes rows where ``save()`` discarded the
    duration, so it is for display. The rental cost uses the stored duration
    and, without one, a recomputed duration only when ``save()`` would have
    accepted the times (``_billable_duration``).

    A towplane and tow pilot are only expected when ``requires_tow`` is true,
    that is when ``launch_method`` is a tow and the towplane is not one of
    the virtual ones (see ``Towplane.is_virtual``). ``is_incomplete()`` and
    ``get_missing_fields()`` only ever flag a flight that has landed.

    ``tow_cost``, ``rental_cost`` and ``instruction_fee_calculated`` are
    computed on access from the towplane's ``TowplaneChargeScheme``, the
    glider's rental rates and the ``siteconfig`` billing settings
    (membership-status discounts or overrides, a minimum billable rental
    time, and the fee waivers for ``is_retrieve`` flights). ``free_tow`` and
    ``free_rental`` force a zero cost (issue #66). Otherwise a cost is
    ``None``, not zero, when it cannot be worked out: the tow cost when there
    is no release altitude, no towplane, or the towplane has no active charge
    scheme; the rental cost when there is no glider or no (or a zero)
    duration.
    ``rental_cost`` applies the glider's ``max_rental_rate`` cap;
    ``rental_cost_calculated`` does not. ``total_cost`` counts a missing cost
    as zero.

    The ``*_actual`` fields hold the frozen amounts. Finalizing the logsheet
    (``logsheet.services.finalize_logsheet_financials``) fills in each one
    that is still empty from the computed value.

    ``split_with`` and ``split_type`` name a second member and the share of
    the cost that member takes.

    ``client_token`` is an optional idempotency token: a non-empty token is
    unique within a logsheet, and the add-flight view uses it to recognise a
    repeated submission. ``clean()`` strips it and turns a blank value into
    ``None``.

    Deleting a member, glider or towplane referenced by a flight sets that
    reference to null rather than deleting the flight. Flights are deleted
    with their logsheet (``CASCADE``), which includes the case where the
    member who created the logsheet is deleted; a flight with a billing
    ledger entry or charge snapshot blocks that delete (``PROTECT`` in
    ``billing``). The airfield is protected from deletion while flights refer
    to it.
    """

    class Meta:
        indexes = [
            models.Index(fields=["pilot"]),
            models.Index(fields=["instructor"]),
            models.Index(fields=["passenger"]),
            models.Index(fields=["logsheet"]),
            models.Index(fields=["logsheet", "id"]),
            models.Index(fields=["towplane", "logsheet"]),
            models.Index(fields=["tow_pilot", "logsheet"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["logsheet", "client_token"],
                condition=models.Q(client_token__isnull=False)
                & ~models.Q(client_token=""),
                name="flight_unique_client_token_per_logsheet",
            )
        ]

    logsheet = models.ForeignKey(
        "Logsheet", on_delete=models.CASCADE, related_name="flights"
    )
    launch_time = models.TimeField(blank=True, null=True)
    landing_time = models.TimeField(blank=True, null=True)
    pilot = models.ForeignKey(
        "members.Member",
        on_delete=models.SET_NULL,
        null=True,
        related_name="flights_as_pilot",
    )
    instructor = models.ForeignKey(
        "members.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="flights_as_instructor",
    )
    glider = models.ForeignKey("logsheet.Glider", on_delete=models.SET_NULL, null=True)
    tow_pilot = models.ForeignKey(
        "members.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="flights_as_tow_pilot",
    )
    towplane = models.ForeignKey(
        "Towplane", on_delete=models.SET_NULL, null=True, blank=True
    )
    duration = models.DurationField(blank=True, null=True)
    passenger = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="flights_as_passenger",
    )

    # Guest name fallbacks (for legacy import)
    guest_pilot_name = models.CharField(max_length=100, blank=True, null=True)
    guest_instructor_name = models.CharField(max_length=100, blank=True, null=True)
    guest_towpilot_name = models.CharField(max_length=100, blank=True, null=True)

    # Legacy name tracking for post-import cleanup or debug
    passenger_name = models.CharField(
        max_length=100, blank=True, help_text="Name of passenger if not a member"
    )
    legacy_pilot_name = models.CharField(max_length=100, blank=True, null=True)
    legacy_instructor_name = models.CharField(max_length=100, blank=True, null=True)
    legacy_passenger_name = models.CharField(max_length=100, blank=True, null=True)
    legacy_towpilot_name = models.CharField(max_length=100, blank=True, null=True)

    # Launch method for winch/self-launch/other
    class LaunchMethod(models.TextChoices):
        TOWPLANE = "tow", "Towplane"
        WINCH = "winch", "Winch"
        SELF = "self", "Self-Launch"
        OTHER = "other", "Other"

    launch_method = models.CharField(
        max_length=10,
        choices=LaunchMethod.choices,
        default=LaunchMethod.TOWPLANE,
    )

    @property
    def requires_tow(self):
        """Return True if this flight's launch method requires a towplane and tow pilot.

        Returns False if:
        - Towplane is virtual (SELF, WINCH, OTHER N-numbers)
        - Launch method is explicitly set to non-tow (winch, self, other)
        """
        # If towplane is virtual (SELF, WINCH, OTHER), no tow pilot needed
        if self.towplane and self.towplane.is_virtual:
            return False
        # Otherwise check launch method
        return self.launch_method == self.LaunchMethod.TOWPLANE

    # Airfield will need to go back in right here.
    airfield = models.ForeignKey("Airfield", on_delete=models.PROTECT, null=True)

    flight_type = models.CharField(max_length=50)  # dual, solo, intro, etc.
    commercial_ride = models.BooleanField(
        default=False,
        help_text="Marks this flight as a commercial ride tracked by ticket.",
    )
    notes = models.TextField(blank=True)
    client_token = models.CharField(max_length=64, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    RELEASE_ALTITUDE_CHOICES = [(i, f"{i} ft") for i in range(0, 7100, 100)]

    release_altitude = models.IntegerField(
        choices=RELEASE_ALTITUDE_CHOICES,
        blank=True,
        null=True,
        help_text="Release altitude in feet (0–7000 in 100ft steps)",
    )
    tow_cost_actual = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    rental_cost_actual = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    instruction_fee_actual = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )

    def clean(self):
        """Normalize client_token for validation paths that call model clean()."""
        val = getattr(self, "client_token", None)
        if isinstance(val, str):
            # Strip outer whitespace and treat empty/whitespace-only as None
            stripped = val.strip()
            self.client_token = stripped if stripped else None

    def is_incomplete(self):
        if self.landing_time is None:
            return False
        if self.release_altitude is None:
            return True
        if self.requires_tow and (self.towplane is None or self.tow_pilot is None):
            return True
        return False

    def get_missing_fields(self):
        missing = []
        if self.landing_time is not None:
            if self.release_altitude is None:
                missing.append("release altitude")
            if self.requires_tow:
                if not self.towplane:
                    missing.append("towplane")
                if not self.tow_pilot:
                    missing.append("tow pilot")
        return missing

    @property
    def status(self):
        if self.landing_time:
            return "landed"
        elif self.launch_time:
            return "flying"
        else:
            return "pending"

    @property
    def tow_cost_calculated(self):
        """
        Calculate tow cost using towplane-specific charging scheme.

        Returns:
            Decimal: The calculated tow cost, or Decimal("0.00") if:
                - free_tow is True (explicitly marked as free)
                - is_retrieve is True AND site config waive_tow_fee_on_retrieve is True
            None: If release_altitude is None or no towplane charge scheme is available.

        Note:
            Instance-level caching of SiteConfiguration via _site_config_cache helps
            reduce queries when this property is accessed multiple times on the same
            Flight instance. For views processing many flights, consider prefetching
            config once and reusing across all instances.
        """
        # Check for free tow flag
        if self.free_tow:
            return Decimal("0.00")

        # Check for retrieve waiver (requires config lookup)
        if self.is_retrieve:
            config = self._get_site_config()
            if config and config.waive_tow_fee_on_retrieve:
                return Decimal("0.00")

        if self.release_altitude is None:
            return None

        # Use towplane-specific charge scheme
        if self.towplane:
            try:
                scheme = self.towplane.charge_scheme
                if scheme.is_active:
                    base_cost = scheme.calculate_tow_cost(self.release_altitude)
                    return self._apply_membership_tow_discount(base_cost, scheme=scheme)
            except TowplaneChargeScheme.DoesNotExist:
                pass

        # No charge scheme available
        return None

    @property
    def rental_cost_calculated(self):
        """
        Calculate rental cost, respecting free flags and waivers.

        Returns:
            Decimal: The calculated rental cost or Decimal("0.00") if:
                - free_rental is True (explicitly marked as free)
                - is_retrieve is True AND site config waive_rental_fee_on_retrieve is True
                - glider has no rental rate
            None: If glider is not set or there is no billable duration
                (see ``_billable_duration``).

        Note:
            Instance-level caching of SiteConfiguration via _site_config_cache helps
            reduce queries when this property is accessed multiple times on the same
            Flight instance.
        """
        # Check for free rental flag
        if self.free_rental:
            return Decimal("0.00")

        # Check for retrieve waiver (requires config lookup)
        if self.is_retrieve:
            config = self._get_site_config()
            if config and config.waive_rental_fee_on_retrieve:
                return Decimal("0.00")

        duration = self._billable_duration()

        if not self.glider or not duration:
            return None

        config = self._get_site_config()

        billable_seconds = Decimal(str(duration.total_seconds()))
        if (
            config
            and config.billing_rules_enabled
            and config.minimum_billable_rental_minutes
        ):
            minimum_seconds = Decimal(
                str(config.minimum_billable_rental_minutes)
            ) * Decimal("60")
            billable_seconds = max(billable_seconds, minimum_seconds)

        hourly_rate = (
            Decimal(str(self.glider.rental_rate))
            if self.glider.rental_rate is not None
            else Decimal("0.00")
        )
        if (
            config
            and config.billing_rules_enabled
            and config.billing_pricing_mode == "matrix"
        ):
            glider_rule = self._get_membership_glider_rental_rule()
            if glider_rule:
                hourly_rate = Decimal(str(glider_rule.hourly_rate_override))

            rule = self._get_membership_billing_rule()
            if (
                not glider_rule
                and rule
                and rule.glider_rental_rate_per_hour_override is not None
            ):
                hourly_rate = Decimal(str(rule.glider_rental_rate_per_hour_override))

        if hourly_rate == Decimal("0.00"):
            return Decimal("0.00")

        hours = billable_seconds / Decimal(3600)
        return hourly_rate * hours

    @property
    def tow_cost(self):
        """
        Calculate tow cost using towplane-specific charging scheme.

        This is the same as tow_cost_calculated - keeping both for compatibility.
        """
        return self.tow_cost_calculated

    @property
    def tow_cost_display(self):
        cost = self.tow_cost
        return f"${cost:.2f}" if cost is not None else "—"

    @property
    def rental_cost(self):
        """
        Calculate rental cost with max rental cap applied.

        Delegates free flag and waiver checks to rental_cost_calculated,
        then applies glider's max rental cap if configured.

        Returns:
            Decimal: Final rental cost with cap applied, or Decimal("0.00") if free.
            None: If glider or duration is not set.
        """
        # Get base rental cost (handles free flags and waivers)
        cost = self.rental_cost_calculated

        # If None or $0, return as-is
        if cost is None or cost == Decimal("0.00"):
            return cost

        # Apply max rental cap if set
        if self.glider and self.glider.max_rental_rate is not None:
            max_rate = Decimal(str(self.glider.max_rental_rate))
            cost = min(cost, max_rate)

        return cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def rental_cost_display(self):
        cost = self.rental_cost
        return f"${cost:.2f}" if cost is not None else "—"

    @property
    def total_cost(self):
        tow = self.tow_cost or 0
        rental = self.rental_cost or 0
        instruction_fee = self.instruction_fee_calculated or 0
        return round(tow + rental + instruction_fee, 2)

    @property
    def total_cost_display(self):
        return f"${self.total_cost:.2f}" if self.total_cost > 0 else "—"

    @property
    def computed_duration(self):
        """Return flight duration as a timedelta.

        Uses the stored DurationField value when available.  Falls back to
        computing launch→landing directly so that flights whose duration was
        never persisted (e.g. fixtures / test data inserted without save())
        still render a meaningful time instead of '--:--'.
        """
        if self.duration is not None:
            return self.duration
        if self.launch_time and self.landing_time:
            from datetime import date as _date
            from datetime import datetime as _datetime
            from datetime import timedelta as _td

            launch_dt = _datetime.combine(_date.today(), self.launch_time)
            land_dt = _datetime.combine(_date.today(), self.landing_time)
            if land_dt < launch_dt:
                land_dt += _td(days=1)
            delta = land_dt - launch_dt
            # Sanity-check: ignore implausible values (>12 h)
            if delta.total_seconds() <= 12 * 3600:
                return delta
        return None

    def _duration_from_times(self):
        """Return the duration ``save()`` stores for the current times.

        ``None`` when either time is missing, or when the landing time is 16
        hours or more earlier on the clock than the launch time, which is
        taken as bad data.
        """
        if not (self.launch_time and self.landing_time):
            return None
        launch_dt = datetime.combine(date.today(), self.launch_time)
        land_dt = datetime.combine(date.today(), self.landing_time)

        # Handle overnight flights (if landing before launch)
        if land_dt < launch_dt:
            if (launch_dt - land_dt).total_seconds() < 16 * 3600:
                land_dt += timedelta(days=1)
            else:
                # probably a bad duration, so throw it away
                return None

        return land_dt - launch_dt

    def _billable_duration(self):
        """Return the duration that rental is charged on, or ``None``.

        The stored duration when there is one. Otherwise the recomputed
        ``computed_duration``, for rows whose duration was never stored, but
        only when ``save()`` would have accepted the times: a duration it
        discarded as bad data is not billed (issue #1277).
        """
        if self.duration is not None:
            return self.duration
        if self._duration_from_times() is None:
            return None
        return self.computed_duration

    def save(self, *args, **kwargs):
        self.duration = self._duration_from_times()
        super().save(*args, **kwargs)

    split_with = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="shared_flights",
    )

    split_type = models.CharField(
        max_length=10,
        choices=[
            ("even", "50/50"),
            ("tow", "Tow Only"),
            ("rental", "Rental Only"),
            ("full", "Full Cost"),
        ],
        null=True,
        blank=True,
    )

    # Special flight type flags (Issue #66)
    is_retrieve = models.BooleanField(
        default=False,
        help_text="This is a retrieve flight (ferrying a glider back after a landout)",
    )
    free_tow = models.BooleanField(
        default=False,
        help_text="No charge for the aerotow (e.g., post-maintenance check flight, club-authorized free flight)",
    )
    free_rental = models.BooleanField(
        default=False,
        help_text="No charge for glider rental (e.g., post-maintenance check flight, club-authorized free flight)",
    )

    def _get_site_config(self):
        """
        Get SiteConfiguration with instance-level caching.

        Returns cached config from _site_config_cache if available,
        otherwise fetches from database and caches for future use.
        """
        config = getattr(self, "_site_config_cache", None)
        if config is None:
            from siteconfig.models import SiteConfiguration

            config = SiteConfiguration.objects.first()
            self._site_config_cache = config
        return config

    def _get_membership_billing_rule(self):
        """Get active membership billing rule with instance-level caching."""
        cached_rule = getattr(self, "_membership_billing_rule_cache", None)
        if cached_rule is not None:
            return cached_rule

        if not self.pilot or not self.pilot.membership_status:
            self._membership_billing_rule_cache = False
            return None

        from siteconfig.models import MembershipBillingRule

        rule = MembershipBillingRule.get_for_membership_status(
            self.pilot.membership_status
        )
        self._membership_billing_rule_cache = rule or False
        return rule

    def _get_membership_glider_rental_rule(self):
        """Get active status+glider rental override with instance-level caching."""
        cached_rule = getattr(self, "_membership_glider_rental_rule_cache", None)
        if cached_rule is not None:
            return cached_rule

        if (
            not self.glider
            or not self.pilot
            or not self.pilot.membership_status
            or not self.glider.pk
        ):
            self._membership_glider_rental_rule_cache = False
            return None

        from siteconfig.models import MembershipGliderRentalRule

        rule = MembershipGliderRentalRule.get_for_membership_status_and_glider(
            self.pilot.membership_status,
            self.glider.pk,
        )
        self._membership_glider_rental_rule_cache = rule or False
        return rule

    def _apply_membership_tow_discount(self, base_cost, scheme=None):
        """Apply optional membership-status tow discount rules to a base cost."""
        if base_cost is None:
            return None

        config = self._get_site_config()
        if not config or not config.billing_rules_enabled:
            return base_cost

        rule = self._get_membership_billing_rule()
        if config.billing_pricing_mode == "matrix":
            return self._apply_membership_tow_matrix(base_cost, scheme, rule)

        discount_percent = config.default_tow_discount_percent or Decimal("0.00")

        # Use a status-specific active rule when available, otherwise fallback to
        # SiteConfiguration default discount percent.
        if rule:
            discount_percent = rule.tow_discount_percent

        factor = Decimal("1.00") - (Decimal(str(discount_percent)) / Decimal("100.00"))
        adjusted = Decimal(str(base_cost)) * factor
        return adjusted.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _apply_membership_tow_matrix(self, base_cost, scheme, rule):
        """Apply matrix-mode tow pricing overrides by membership status."""
        if base_cost is None or not scheme:
            return base_cost

        if not rule:
            return base_cost

        base_hookup = Decimal(str(scheme.hookup_fee or Decimal("0.00")))
        base_altitude_component = Decimal(str(base_cost)) - base_hookup
        if base_altitude_component < Decimal("0.00"):
            base_altitude_component = Decimal("0.00")

        hookup_fee = (
            Decimal(str(rule.tow_hookup_fee_override))
            if rule.tow_hookup_fee_override is not None
            else base_hookup
        )

        if (
            rule.tow_rate_per_1000ft_override is not None
            and self.release_altitude is not None
        ):
            altitude_units = Decimal((self.release_altitude + 999) // 1000)
            altitude_component = altitude_units * Decimal(
                str(rule.tow_rate_per_1000ft_override)
            )
        else:
            altitude_component = base_altitude_component

        total = hookup_fee + altitude_component
        return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def instruction_fee_calculated(self):
        """Calculate optional flat per-flight instruction fee."""
        if not self.instructor:
            return Decimal("0.00")

        config = self._get_site_config()
        if (
            not config
            or not config.billing_rules_enabled
            or not config.instructor_time_charges_enabled
        ):
            return Decimal("0.00")

        if config.billing_pricing_mode != "matrix":
            return Decimal("0.00")

        rule = self._get_membership_billing_rule()
        if not rule or not rule.charge_instruction_per_instructed_flight:
            return Decimal("0.00")

        return Decimal(str(rule.instruction_flat_fee_per_flight or Decimal("0.00")))

    def __str__(self):
        return f"{self.pilot} in {self.glider} at {self.launch_time}"


class FlightSplitRequest(models.Model):
    """A member-approved proposal to change a finalized flight allocation."""

    class SplitType(models.TextChoices):
        EVEN = "even", "50/50"
        TOW = "tow", "Tow Only"
        RENTAL = "rental", "Rental Only"
        FULL = "full", "Full Cost"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"
        EXPIRED = "expired", "Expired"
        STALE = "stale", "Stale"
        LOCKED = "locked", "Locked by accounting period"

    flight = models.ForeignKey(
        Flight, on_delete=models.CASCADE, related_name="split_requests"
    )
    requester = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name="made_flight_split_requests"
    )
    requested_member = models.ForeignKey(
        Member, on_delete=models.PROTECT, related_name="received_flight_split_requests"
    )
    split_type = models.CharField(max_length=10, choices=SplitType.choices)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING
    )
    reason = models.TextField(blank=True)
    resolution_reason = models.TextField(blank=True)
    allocation_version = models.PositiveIntegerField()
    token = models.UUIDField(default=uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("flight",),
                condition=models.Q(status="pending"),
                name="one_pending_split_request_per_flight",
            ),
            models.CheckConstraint(
                condition=~models.Q(requester=models.F("requested_member")),
                name="split_request_requester_differs_from_requested_member",
            ),
        ]

    def clean(self):
        if self.requester_id == self.requested_member_id:
            raise ValidationError("A member cannot request a split with themselves.")

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class FlightSplitEmailOutbox(models.Model):
    """A split notification queued in the same transaction as the request change."""

    split_request = models.ForeignKey(FlightSplitRequest, on_delete=models.CASCADE)
    recipient = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="flight_split_email_jobs",
        null=True,
        blank=True,
    )
    request_status = models.CharField(
        max_length=10, choices=FlightSplitRequest.Status.choices
    )
    queued_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    attempt_count = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)


class CommercialTicket(models.Model):
    """A ticket for a commercial ride.

    A ticket starts ``AVAILABLE`` and ends either ``REDEEMED`` on a flight or
    ``REFUNDED``. ``transition_to`` only allows a change out of ``AVAILABLE``
    unless it is called with ``allow_admin_override=True``. That rule is not
    enforced by ``save`` or ``clean``: setting ``status`` directly and saving,
    as the Django admin does, bypasses it.

    Validation requires a redeemed ticket to be linked to a ``flight`` and a
    refunded one not to be. If the flight of a redeemed ticket is later
    deleted the link is cleared and the ticket stays redeemed; such a ticket
    cannot be used for another ride (``REDEEMED_FLIGHT_DELETED_MESSAGE``)
    until its status is set back to available or it is linked to a flight
    again, both of which the Django admin allows. An available ticket may be
    linked only to a flight that has not launched yet, which reserves it for
    that flight.

    ``redeemed_at`` and ``refunded_at`` are maintained by ``save``. Create
    tickets with ``issue_next_available`` to get sequential ticket numbers.
    Gift certificate details and ``amount_paid`` are optional.
    """

    class Status(models.TextChoices):
        AVAILABLE = "available", "Available"
        REDEEMED = "redeemed", "Redeemed"
        REFUNDED = "refunded", "Refunded"

    # Shown by the flight form, the flight views and ``CommercialRide`` when
    # a redeemed ticket that has lost its flight is entered for a ride.
    REDEEMED_FLIGHT_DELETED_MESSAGE = (
        "Ticket was redeemed on a flight that has since been deleted. It "
        "cannot be used again until an administrator makes it available."
    )

    class RideType(models.TextChoices):
        STANDARD = "standard", "Standard"
        EXTENDED = "extended", "Extended"

    ticket_number = models.CharField(max_length=50, unique=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.AVAILABLE,
        db_index=True,
    )
    ride_type = models.CharField(
        max_length=20,
        choices=RideType.choices,
        default=RideType.STANDARD,
    )
    amount_paid = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
    )
    gift_certificate_number = models.CharField(max_length=100, blank=True)
    gift_certificate_expires_on = models.DateField(null=True, blank=True)
    remarks = models.TextField(blank=True)
    flight = models.OneToOneField(
        "Flight",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="commercial_ticket",
    )
    entered_by = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="commercial_tickets_entered",
    )
    entered_at = models.DateTimeField(auto_now_add=True)
    redeemed_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-entered_at"]
        indexes = [
            models.Index(fields=["status", "entered_at"]),
        ]

    @classmethod
    def _next_ticket_sequence(cls, prefix="T-", pad=6):
        """Return next numeric sequence for ticket numbers matching prefix.

        Fast path uses DB ordering over fixed-width ticket numbers (for example,
        ``T-000123``) so issuance does not scan the full table each time.
        Falls back to a one-time legacy scan when older variable-width numbers
        are present.
        """
        prefixed = cls.objects.filter(ticket_number__startswith=prefix)

        standard_length = len(prefix) + pad
        latest_standard = (
            prefixed.annotate(ticket_len=Length("ticket_number"))
            .filter(ticket_len=standard_length)
            .order_by("-ticket_number")
            .values_list("ticket_number", flat=True)
            .first()
        )
        if latest_standard:
            return int(latest_standard[len(prefix) :]) + 1

        max_value = 0
        for ticket_number in prefixed.values_list("ticket_number", flat=True):
            suffix = ticket_number[len(prefix) :]
            if suffix.isdigit():
                max_value = max(max_value, int(suffix))
        return max_value + 1

    @classmethod
    def issue_next_available(
        cls,
        *,
        entered_by=None,
        ride_type=RideType.STANDARD,
        amount_paid=None,
        gift_certificate_number="",
        gift_certificate_expires_on=None,
        remarks="",
        prefix="T-",
        pad=6,
        max_attempts=25,
    ):
        """Create an AVAILABLE ticket with a unique sequential ticket number."""
        base_seq = cls._next_ticket_sequence(prefix=prefix, pad=pad)

        for attempt in range(max_attempts):
            ticket_number = f"{prefix}{base_seq + attempt:0{pad}d}"
            try:
                return cls.objects.create(
                    ticket_number=ticket_number,
                    entered_by=entered_by,
                    ride_type=ride_type,
                    amount_paid=amount_paid,
                    gift_certificate_number=gift_certificate_number,
                    gift_certificate_expires_on=gift_certificate_expires_on,
                    remarks=remarks,
                )
            except IntegrityError:
                continue
            except ValidationError as exc:
                ticket_number_errors = []
                if hasattr(exc, "message_dict"):
                    ticket_number_errors = exc.message_dict.get("ticket_number", [])

                if ticket_number_errors and any(
                    "unique" in str(error).lower()
                    or "already exists" in str(error).lower()
                    for error in ticket_number_errors
                ):
                    continue
                raise

        raise ValidationError(
            "Could not allocate a unique commercial ticket number. Please try again."
        )

    def clean(self):
        """Validate that the flight link is consistent with the status.

        Raises:
            ValidationError: If a redeemed ticket has no flight, a refunded
                ticket has one, or an available ticket is linked to a flight
                that has already launched.
        """
        if self.status == self.Status.REDEEMED and not self.flight:
            raise ValidationError(
                {"flight": "Redeemed tickets must be linked to a flight."}
            )

        if self.status == self.Status.REFUNDED and self.flight:
            raise ValidationError(
                {"flight": "Refunded tickets cannot be linked to a flight."}
            )

        if self.status == self.Status.AVAILABLE and self.flight:
            # Pending flights may soft-lock an available ticket before launch.
            if self.flight.launch_time is not None:
                raise ValidationError(
                    {
                        "flight": (
                            "Available tickets can only be linked to pending flights. "
                            "Launched flights must use redeemed tickets."
                        )
                    }
                )

    def transition_to(self, new_status, *, flight=None, allow_admin_override=False):
        """Move the ticket to ``new_status``, set its flight link, and save.

        Normally only ``AVAILABLE`` to ``REDEEMED`` or ``REFUNDED`` is
        allowed. The ticket's ``flight`` is replaced by the ``flight``
        argument, so omitting it clears the link.

        Args:
            new_status: The ``Status`` to move to.
            flight: The flight to link, or None to clear the link.
            allow_admin_override: Skip the transition check, allowing any
                status change. Model validation still runs on save.

        Raises:
            ValidationError: If the transition is not allowed, or the
                resulting ticket fails validation. In the second case the
                instance keeps the new ``status`` and ``flight`` unsaved.
        """
        current = str(self.status)
        new_status_value = str(new_status)

        if not allow_admin_override:
            allowed: dict[str, set[str]] = {
                self.Status.AVAILABLE.value: {
                    self.Status.REDEEMED.value,
                    self.Status.REFUNDED.value,
                },
                self.Status.REDEEMED.value: set(),
                self.Status.REFUNDED.value: set(),
            }
            if new_status_value not in allowed.get(current, set()):
                raise ValidationError(
                    f"Invalid ticket transition: {current} -> {new_status_value}."
                )

        self.status = new_status_value
        self.flight = flight
        self.save()

    def save(self, *args, **kwargs):
        """Save after syncing the status timestamps and running validation.

        The timestamp for the current status (``redeemed_at`` or
        ``refunded_at``) is set if it is empty and otherwise left alone. The
        other one is cleared, and both are cleared for an available ticket.

        Raises:
            ValidationError: If the ticket fails validation.
        """
        now = timezone.now()

        if self.status == self.Status.REDEEMED:
            self.redeemed_at = self.redeemed_at or now
            self.refunded_at = None
        elif self.status == self.Status.REFUNDED:
            self.refunded_at = self.refunded_at or now
            self.redeemed_at = None
        else:
            self.redeemed_at = None
            self.refunded_at = None

        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Ticket {self.ticket_number} ({self.status})"


class CommercialPassenger(models.Model):
    """The passenger for a ``CommercialTicket``; at most one per ticket.

    Holds optional contact details and whether the waiver has been signed.
    """

    ticket = models.OneToOneField(
        CommercialTicket,
        on_delete=models.CASCADE,
        related_name="passenger",
    )
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    waiver_signed = models.BooleanField(default=False)

    def __str__(self):
        full_name = f"{self.first_name} {self.last_name}".strip()
        return full_name or f"Passenger for {self.ticket.ticket_number}"


class CommercialRide(models.Model):
    """Links a ``Flight`` to the ``CommercialTicket`` used for it.

    Also records the ``commercial_pilot`` who flew it and an optional
    ``revenue_amount``. A flight has at most one ride record, and so does a
    ticket.

    Saving a ride updates its ticket: an available ticket is redeemed once
    the flight has launched, or reserved for the flight while it is still
    pending.
    """

    flight = models.OneToOneField(
        Flight,
        on_delete=models.CASCADE,
        related_name="commercial_ride_record",
    )
    ticket = models.OneToOneField(
        CommercialTicket,
        on_delete=models.PROTECT,
        related_name="ride_record",
    )
    commercial_pilot = models.ForeignKey(
        Member,
        on_delete=models.PROTECT,
        related_name="commercial_rides_as_pilot",
    )
    revenue_amount = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        """Validate that the ticket can be used for this flight.

        ``save`` links or redeems an available ticket before it calls this,
        so the checks on available tickets take effect when validation runs
        without ``save``, for example from a form or the Django admin.
        ``save`` makes the different-flight check itself, against the stored
        ticket, before it changes the ticket.

        Raises:
            ValidationError: If the ticket is refunded, is already linked to
                a different flight, is redeemed with no flight (the flight
                it was redeemed on was deleted), or is still available
                although the flight has launched.
        """
        if self.ticket.status == CommercialTicket.Status.REFUNDED:
            raise ValidationError(
                {"ticket": "Commercial ride ticket cannot be refunded."}
            )

        # One sold ticket pays for one ride. A redeemed ticket whose flight
        # was deleted has been used, and nothing records for what, so it is
        # not quietly taken for another flight (issue #1383).
        if (
            self.ticket.status == CommercialTicket.Status.REDEEMED
            and self.ticket.flight_id is None
        ):
            raise ValidationError(
                {"ticket": CommercialTicket.REDEEMED_FLIGHT_DELETED_MESSAGE}
            )

        if self.ticket.status == CommercialTicket.Status.AVAILABLE:
            if self.flight.launch_time is not None:
                raise ValidationError(
                    {
                        "ticket": (
                            "Launched commercial flights must use redeemed tickets."
                        )
                    }
                )
            if self.ticket.flight_id not in {None, self.flight_id}:
                raise ValidationError(
                    {"ticket": "Ticket is already linked to a different flight."}
                )

        if (
            self.ticket.status == CommercialTicket.Status.REDEEMED
            and self.ticket.flight_id != self.flight_id
        ):
            raise ValidationError(
                {"ticket": "Ticket is already linked to a different flight."}
            )

        if self.ticket.flight_id and self.ticket.flight_id != self.flight_id:
            raise ValidationError(
                {"ticket": "Ticket is already linked to a different flight."}
            )

    def save(self, *args, **kwargs):
        """Update the ticket for this flight, then validate and save.

        The ticket's stored status, flight and timestamps are read again
        under a row lock, replacing those values on the ``ticket`` instance,
        so the decision does not rest on a copy loaded earlier. An available
        ticket that is linked to a different flight is then refused.
        Otherwise an available ticket is pointed at this flight: linked if
        the flight has not launched, redeemed if it has. The ride is then
        validated and saved.

        All of this runs in one transaction. If anything in it fails, the
        stored ticket is left as it was and the ``ticket`` instance is put
        back to the stored values, so the same ride can be corrected and
        saved again.

        Raises:
            ValidationError: If the ticket is linked to a different flight,
                or the ride or the ticket fails validation.
        """
        ticket = self.ticket
        state_fields = ("status", "flight_id", "redeemed_at", "refunded_at")
        stored = None
        try:
            with transaction.atomic():
                if ticket.pk is not None:
                    ticket.refresh_from_db(
                        fields=["status", "flight", "redeemed_at", "refunded_at"],
                        from_queryset=CommercialTicket.objects.select_for_update(),
                    )
                    stored = {name: getattr(ticket, name) for name in state_fields}

                # clean() makes this check too, but only after the block
                # below has pointed the ticket at this flight, when it can
                # no longer fail.
                if (
                    ticket.status == CommercialTicket.Status.AVAILABLE
                    and ticket.flight_id not in {None, self.flight_id}
                ):
                    raise ValidationError(
                        {"ticket": "Ticket is already linked to a different flight."}
                    )

                if ticket.status == CommercialTicket.Status.AVAILABLE:
                    if self.flight.launch_time is None:
                        if ticket.flight_id != self.flight_id:
                            ticket.flight = self.flight
                            ticket.save()
                    else:
                        ticket.transition_to(
                            CommercialTicket.Status.REDEEMED,
                            flight=self.flight,
                            allow_admin_override=True,
                        )
                self.full_clean()
                super().save(*args, **kwargs)
        except Exception:
            # The transaction has rolled the ticket row back; make the
            # instance agree with it again.
            if stored is not None:
                for name, value in stored.items():
                    setattr(ticket, name, value)
            raise

    def __str__(self):
        return f"Commercial ride {self.ticket.ticket_number} ({self.flight_id})"


####################################################
# RevisionLog model
####################################################
class RevisionLog(models.Model):
    """An audit entry for a change to a logsheet's finalized state.

    ``logsheet.services.finalize_logsheet_financials`` writes a row with the
    note "Logsheet finalized", and the manage view writes one when a
    finalized logsheet is reopened for revision. Finalizing by another route
    (the admin, the ``import_ops_days`` command) writes none.

    ``logsheet.utils.permissions.can_unfinalize_logsheet`` lets the member on
    the most recent finalization row reopen the logsheet, in addition to the
    roles that always may. It finds that row by the exact note text, so
    changing the text breaks the lookup.

    Deleting the member keeps the entry with ``revised_by`` set to null.
    """

    logsheet = models.ForeignKey(
        "Logsheet", on_delete=models.CASCADE, related_name="revisions"
    )
    revised_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True)
    revised_at = models.DateTimeField(auto_now_add=True)
    note = models.TextField(blank=True)

    def __str__(self):
        return f"Revised by {self.revised_by} on {self.revised_at}"


class FinalizationEmailOutbox(models.Model):
    """Durable queue record for post-finalization summary email delivery."""

    STATUS_PENDING = "pending"
    STATUS_SENT = "sent"
    STATUS_FAILED = "failed"
    # Terminal status for a job that resolved zero recipients (for example an
    # empty configured members list), so it stays distinguishable from a
    # successful send instead of being silently marked sent.
    STATUS_SKIPPED = "skipped"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_SENT, "Sent"),
        (STATUS_FAILED, "Failed"),
        (STATUS_SKIPPED, "Skipped"),
    ]

    logsheet = models.OneToOneField(
        "Logsheet",
        on_delete=models.CASCADE,
        related_name="finalization_email_outbox",
    )
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    queued_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["queued_at"]

    def __str__(self):
        return f"FinalizationEmailOutbox(logsheet={self.logsheet_id}, status={self.status})"


class StatsDumpOutbox(models.Model):
    """Durable queue record for asynchronous stats dump CSV generation."""

    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_READY = "ready"
    STATUS_FAILED = "failed"
    STATUS_EXPIRED = "expired"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PROCESSING, "Processing"),
        (STATUS_READY, "Ready"),
        (STATUS_FAILED, "Failed"),
        (STATUS_EXPIRED, "Expired or retired"),
    ]

    requested_by = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="stats_dump_exports",
    )
    status = models.CharField(
        max_length=16,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    result_file = models.FileField(
        upload_to=stats_dump_upload_to, storage=StatsDumpStorage(), blank=True
    )
    result_filename = models.CharField(max_length=255, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    queued_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-queued_at"]

    def __str__(self):
        return f"StatsDumpOutbox(id={self.pk}, status={self.status})"


####################################################
# Towplane model
####################################################
class Towplane(models.Model):
    """A towplane, referenced by each towed flight in a logsheet.

    Three reserved ``n_number`` values (``VIRTUAL_N_NUMBERS``: SELF, WINCH,
    OTHER, compared case-insensitively) mark "virtual" towplanes that stand in
    for other launch methods. ``is_virtual`` identifies them; they need no
    tow pilot, tach times, fuel data or closeout entries.

    ``next_oil_change_due`` and ``next_100hr_due`` are tach times. When a
    logsheet is finalized, ``Logsheet.save`` compares them with the day's
    ending tach and raises a ``MaintenanceIssue`` when either is close or
    overdue (the 100-hour check only if ``requires_100hr_inspection`` is
    set). ``is_grounded`` is true while the towplane has an unresolved issue
    marked ``grounded``.

    ``hourly_rental_rate`` prices non-towing use of the aircraft (see
    ``TowplaneCloseout`` and ``TowplaneRentalCharge``). The ``photo_url_*``
    properties fall back to a larger image when a thumbnail is missing.
    """

    name = models.CharField(max_length=100)
    make = models.CharField(max_length=100, blank=True, null=True)
    model = models.CharField(max_length=100, blank=True, null=True)
    n_number = models.CharField(max_length=50)  # e.g., N-number
    photo = models.ImageField(upload_to=upload_towplane_photo, blank=True, null=True)
    photo_medium = models.ImageField(
        upload_to=upload_towplane_photo_medium,
        blank=True,
        null=True,
        help_text="150x150 square thumbnail. Auto-generated when photo is uploaded via admin.",
    )
    photo_small = models.ImageField(
        upload_to=upload_towplane_photo_small,
        blank=True,
        null=True,
        help_text="100x100 square thumbnail. Auto-generated when photo is uploaded via admin.",
    )
    is_active = models.BooleanField(default=True)
    club_owned = models.BooleanField(default=False)
    initial_hours = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        default=Decimal("0.0"),
        validators=[MinValueValidator(0)],
        help_text="Starting Hobbs/total time when electronic logging began (decimal hours).",
    )
    oil_change_interval = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        default=Decimal("50.0"),
        help_text="Hours between oil changes (default 50, but configurable per aircraft).",
    )
    next_oil_change_due = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        blank=True,
        null=True,
        help_text="Tach time at which next oil change is due.",
    )
    last_oil_change_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date of the most recent recorded oil change (club local date).",
    )
    last_oil_change_tach = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        null=True,
        blank=True,
        help_text="Tach time at the most recent recorded oil change.",
    )
    requires_100hr_inspection = models.BooleanField(
        default=False, help_text="Check if this towplane requires 100-hour inspections."
    )
    next_100hr_due = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        blank=True,
        null=True,
        help_text="Tach time at which next 100-hour inspection is due.",
    )
    hourly_rental_rate = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
        help_text="Hourly rental rate for non-towing flights (sightseeing, flight reviews, retrieval, etc.) in USD per hour.",
    )

    class Meta:
        ordering = ["name"]

    # N-numbers used for non-towplane launch methods (no closeout data needed)
    VIRTUAL_N_NUMBERS = {"SELF", "WINCH", "OTHER"}

    @property
    def is_virtual(self):
        """Return True if this is a virtual towplane (self-launch, winch, other).

        Virtual towplanes don't require tach times, fuel data, or closeout entries.
        """
        return self.n_number.upper() in self.VIRTUAL_N_NUMBERS

    def __str__(self):
        return f"{self.name} ({self.n_number})"

    @property
    def is_grounded(self):
        return MaintenanceIssue.objects.filter(
            towplane=self, grounded=True, resolved=False
        ).exists()

    def get_active_issues(self):
        return MaintenanceIssue.objects.filter(towplane=self, resolved=False)

    @property
    def photo_url_medium(self):
        """Return URL for medium (150x150) thumbnail, falling back to full photo."""
        if self.photo_medium:
            if hasattr(self.photo_medium, "url"):
                return self.photo_medium.url
            return f"{settings.MEDIA_URL}{self.photo_medium}"
        # Fallback to full photo
        if self.photo:
            if hasattr(self.photo, "url"):
                return self.photo.url
            return f"{settings.MEDIA_URL}{self.photo}"
        return None

    @property
    def photo_url_small(self):
        """Return URL for small (100x100) thumbnail, falling back to medium, then full."""
        if self.photo_small:
            if hasattr(self.photo_small, "url"):
                return self.photo_small.url
            return f"{settings.MEDIA_URL}{self.photo_small}"
        # Fallback chain: medium -> full (reuse photo_url_medium for both)
        return self.photo_url_medium


####################################################
# Glider model
####################################################
class Glider(models.Model):
    """A glider that can be recorded on flights, club-owned or private.

    Club gliders are maintained in the Django admin; the visiting-pilot
    sign-in views also create private gliders (``club_owned=False``).
    ``rental_rate`` is in dollars per hour and ``max_rental_rate`` caps the
    rental charge for a single flight (see ``Flight.rental_cost``).

    ``is_grounded`` is true while the glider has an unresolved
    ``MaintenanceIssue`` marked ``grounded``. For a glider that requires
    100-hour inspections, ``next_100hr_due`` is compared against
    ``initial_hours`` plus logged flight time when a logsheet is finalized
    (see ``Logsheet.save``).

    The ``photo_url_*`` properties fall back to a larger image when a
    thumbnail is missing.
    """

    make = models.CharField(max_length=100)
    model = models.CharField(max_length=100)
    # Registration (e.g. N123AB)
    n_number = models.CharField(max_length=20, unique=True)
    competition_number = models.CharField(max_length=10, blank=True)
    seats = models.PositiveIntegerField(default=2)
    photo = models.ImageField(upload_to=upload_glider_photo, blank=True, null=True)
    photo_medium = models.ImageField(
        upload_to=upload_glider_photo_medium,
        blank=True,
        null=True,
        help_text="150x150 square thumbnail. Auto-generated when photo is uploaded via admin.",
    )
    photo_small = models.ImageField(
        upload_to=upload_glider_photo_small,
        blank=True,
        null=True,
        help_text="100x100 square thumbnail. Auto-generated when photo is uploaded via admin.",
    )
    rental_rate = models.DecimalField(
        max_digits=6, decimal_places=2, blank=True, null=True
    )
    max_rental_rate = models.DecimalField(
        max_digits=6, decimal_places=2, blank=True, null=True
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Uncheck to hide this glider from flight entry dropdowns",
    )
    club_owned = models.BooleanField(default=True)
    initial_hours = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        default=Decimal("0.0"),
        validators=[MinValueValidator(0)],
        help_text="Starting Hobbs/total time when electronic logging began (decimal hours).",
    )
    requires_100hr_inspection = models.BooleanField(
        default=False, help_text="Check if this glider requires 100-hour inspections."
    )
    next_100hr_due = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        blank=True,
        null=True,
        help_text="Cumulative hours at which next 100-hour inspection is due.",
    )

    owners = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        related_name="gliders_owned",
        blank=True,
        help_text="Members who own this glider",
    )

    def __str__(self):
        parts = []
        if self.competition_number:
            parts.append(self.competition_number.upper())
        if self.n_number:
            parts.append(self.n_number.upper())
        if self.model:
            parts.append(self.model)
        return " / ".join(parts)

    @property
    def is_grounded(self):
        return MaintenanceIssue.objects.filter(
            glider=self, grounded=True, resolved=False
        ).exists()

    @property
    def has_expired_maintenance_deadlines(self):
        """Return True if this glider has any maintenance deadlines already past due."""
        return MaintenanceDeadline.objects.filter(
            glider=self,
            due_date__lt=timezone.localdate(),
        ).exists()

    def get_expired_maintenance_deadlines(self):
        """Return expired maintenance deadlines ordered oldest-first."""
        return MaintenanceDeadline.objects.filter(
            glider=self,
            due_date__lt=timezone.localdate(),
        ).order_by("due_date")

    def get_active_issues(self):
        return MaintenanceIssue.objects.filter(glider=self, resolved=False)

    @property
    def photo_url_medium(self):
        """Return URL for medium (150x150) thumbnail, falling back to full photo."""
        if self.photo_medium:
            if hasattr(self.photo_medium, "url"):
                return self.photo_medium.url
            return f"{settings.MEDIA_URL}{self.photo_medium}"
        # Fallback to full photo
        if self.photo:
            if hasattr(self.photo, "url"):
                return self.photo.url
            return f"{settings.MEDIA_URL}{self.photo}"
        return None

    @property
    def photo_url_small(self):
        """Return URL for small (100x100) thumbnail, falling back to medium, then full."""
        if self.photo_small:
            if hasattr(self.photo_small, "url"):
                return self.photo_small.url
            return f"{settings.MEDIA_URL}{self.photo_small}"
        # Fallback chain: medium -> full (reuse photo_url_medium for both)
        return self.photo_url_medium


####################################################
# Airfield model
####################################################
class Airfield(models.Model):
    """An airfield the club can operate from.

    Logsheets and flights refer to an airfield, and it cannot be deleted
    while any do (both use ``on_delete=PROTECT``). Airfields are maintained in
    the Django admin.
    """

    identifier = models.CharField(max_length=10, unique=True)  # e.g., KFRR
    # e.g., Front Royal Warren County Airport
    name = models.CharField(max_length=100)
    photo = models.ImageField(upload_to=upload_airfield_photo, blank=True, null=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.identifier} – {self.name}"


####################################################
# Logsheet model
####################################################
class Logsheet(models.Model):
    """One day of flight operations at one airfield.

    There is at most one logsheet per ``log_date`` and ``airfield``. It
    records the duty crew for the day and is the parent of the day's flights,
    closeouts, payments and charges.

    ``save()`` has side effects on any save that leaves ``finalized`` true
    when it was not before, including re-finalizing a reopened logsheet:

    - For each ``TowplaneCloseout`` with an ending tach, a
      ``MaintenanceIssue`` is raised when the towplane's next oil change or
      100-hour inspection is within ``MAINTENANCE_WARNING_HOURS`` hours, and a
      grounding issue when it is overdue.
    - A 100-hour check is made for each glider flown that day that requires
      the inspection, using its ``initial_hours`` plus the flight time logged
      up to this date. It uses the same ``MAINTENANCE_WARNING_HOURS``
      warning threshold and grounds the glider when the inspection is overdue.
    - Each ``AircraftMeister`` of an aircraft with an unresolved issue on
      this logsheet gets an in-app notification, unless an identical
      undismissed one already exists.

    Saving an already finalized logsheet does not repeat these. Finalization
    normally goes through ``logsheet.services.finalize_logsheet_financials``,
    which also freezes the flight costs and writes a ``RevisionLog`` row.

    Deleting the airfield is blocked while logsheets refer to it. Deleting
    the member in ``created_by`` deletes the logsheet and its flights
    (``CASCADE``), unless a billing ledger entry or charge snapshot for one
    of its flights blocks it; the duty crew fields are set to null instead.
    """

    log_date = models.DateField()
    airfield = models.ForeignKey(Airfield, on_delete=models.PROTECT)
    created_by = models.ForeignKey(Member, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    finalized = models.BooleanField(default=False)

    duty_officer = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_duty_officer",
        limit_choices_to={"duty_officer": True},
    )
    assistant_duty_officer = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_assistant_duty_officer",
        limit_choices_to={"assistant_duty_officer": True},
    )
    duty_instructor = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_duty_instructor",
        limit_choices_to={"instructor": True},
    )
    surge_instructor = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_surge_instructor",
        limit_choices_to={"instructor": True},
    )
    tow_pilot = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_tow_pilot",
        limit_choices_to={"towpilot": True},
    )
    surge_tow_pilot = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="log_surge_tow_pilot",
        limit_choices_to={"towpilot": True},
    )
    default_towplane = models.ForeignKey(
        Towplane, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta:
        permissions = (
            ("can_manage_logsheet_finances", "Can manage logsheet finances"),
            ("can_export_logsheet_finances", "Can export logsheet finances"),
            ("can_export_stats_dump", "Can export raw flight statistics"),
            (
                "can_manage_maintenance_deadlines",
                "Can manage maintenance deadlines fleet-wide",
            ),
            ("can_manage_oil_changes", "Can manage towplane oil changes fleet-wide"),
            ("can_issue_commercial_tickets", "Can issue and manage commercial tickets"),
            ("can_view_tow_logbook", "Can view tow pilot logbooks"),
        )
        unique_together = ("log_date", "airfield")

    def __str__(self):
        return f"{self.log_date} @ {self.airfield}"

    def save(self, *args, **kwargs):
        from decimal import Decimal

        from logsheet.models import MaintenanceIssue

        is_new = self.pk is None
        # Fetch previous finalized state if updating
        if not is_new:
            old = Logsheet.objects.get(pk=self.pk)
            was_finalized = old.finalized
        else:
            was_finalized = False
        super().save(*args, **kwargs)
        # Only run automation if just finalized
        if not was_finalized and self.finalized:
            # --- Towplane oil change and 100hr checks ---
            for closeout in self.towplane_closeouts.all():
                towplane = closeout.towplane
                stop_tach = closeout.end_tach
                # Oil change logic
                if towplane.next_oil_change_due:
                    due = towplane.next_oil_change_due
                    towplane.oil_change_interval or Decimal("50.0")
                    if stop_tach is not None:
                        hours_to_due = due - stop_tach
                        if (
                            hours_to_due <= MAINTENANCE_WARNING_HOURS
                            and hours_to_due > 0
                        ):
                            MaintenanceIssue.objects.get_or_create(
                                towplane=towplane,
                                logsheet=self,
                                description=f"Towplane oil change due in {hours_to_due:.1f} hours (at {due}).",
                                grounded=False,
                                resolved=False,
                            )
                        elif hours_to_due <= 0:
                            MaintenanceIssue.objects.get_or_create(
                                towplane=towplane,
                                logsheet=self,
                                description=f"Towplane oil change OVERDUE (due at {due}, now {stop_tach}).",
                                grounded=True,
                                resolved=False,
                            )
                # 100hr logic
                if towplane.requires_100hr_inspection and towplane.next_100hr_due:
                    due = towplane.next_100hr_due
                    if stop_tach is not None:
                        hours_to_due = due - stop_tach
                        if (
                            hours_to_due <= MAINTENANCE_WARNING_HOURS
                            and hours_to_due > 0
                        ):
                            MaintenanceIssue.objects.get_or_create(
                                towplane=towplane,
                                logsheet=self,
                                description=f"Towplane 100-hour inspection due in {hours_to_due:.1f} hours (at {due}).",
                                grounded=False,
                                resolved=False,
                            )
                        elif hours_to_due <= 0:
                            MaintenanceIssue.objects.get_or_create(
                                towplane=towplane,
                                logsheet=self,
                                description=f"Towplane 100-hour inspection OVERDUE (due at {due}, now {stop_tach}).",
                                grounded=True,
                                resolved=False,
                            )
            # --- Glider 100hr checks ---
            for glider in self.flights.values_list("glider", flat=True).distinct():
                if not glider:
                    continue
                g = Glider.objects.filter(pk=glider).first()
                if not g or not g.requires_100hr_inspection or not g.next_100hr_due:
                    continue
                # Calculate cumulative hours for this glider up to this logsheet
                # (Assume initial_hours + sum of all durations for this glider)
                from django.db.models import DurationField, ExpressionWrapper, F, Sum

                flights = g.flight_set.all().filter(
                    logsheet__log_date__lte=self.log_date
                )
                # Sum() is None when there are no flights or none of them has
                # a stored duration; either way no flight time is counted.
                total_duration = flights.aggregate(
                    s=Sum(
                        ExpressionWrapper(F("duration"), output_field=DurationField())
                    )
                )["s"]
                total_seconds = total_duration.total_seconds() if total_duration else 0
                cum_hours = (g.initial_hours or Decimal("0.0")) + Decimal(
                    total_seconds or 0
                ) / Decimal(3600)
                due = g.next_100hr_due
                hours_to_due = due - cum_hours
                if hours_to_due <= MAINTENANCE_WARNING_HOURS and hours_to_due > 0:
                    MaintenanceIssue.objects.get_or_create(
                        glider=g,
                        logsheet=self,
                        description=f"Glider 100-hour inspection due in {hours_to_due:.1f} hours (at {due}).",
                        grounded=False,
                        resolved=False,
                    )
                elif hours_to_due <= 0:
                    MaintenanceIssue.objects.get_or_create(
                        glider=g,
                        logsheet=self,
                        description=f"Glider 100-hour inspection OVERDUE (due at {due}, now {cum_hours:.1f}).",
                        grounded=True,
                        resolved=False,
                    )

            # --- Notify maintenance officers about all unresolved issues on this logsheet ---
            # This serves as a fallback/safety net for in-app notifications.
            # Issue #463: The signal now sends emails immediately on issue creation.
            # This block ensures in-app notifications exist even if:
            # 1. Issues were created before Issue #463 fix was deployed
            # 2. Signal email sending failed
            # 3. Auto-generated issues (oil changes, 100hr) that were just created above
            #
            # Note: The signal also creates in-app notifications, but the deduplication
            # logic below ensures we don't create duplicates.
            from notifications.models import Notification

            unresolved_issues = MaintenanceIssue.objects.filter(
                logsheet=self, resolved=False
            ).select_related("glider", "towplane")

            for issue in unresolved_issues:
                # Get the aircraft meisters
                if issue.glider:
                    meisters = issue.glider.aircraftmeister_set.select_related(
                        "member"
                    ).all()
                elif issue.towplane:
                    meisters = issue.towplane.aircraftmeister_set.select_related(
                        "member"
                    ).all()
                else:
                    meisters = []

                if not meisters:
                    continue

                # Create notification message
                message = f"Maintenance issue reported for {issue.glider or issue.towplane}: {issue.description[:100]}"
                try:
                    from django.urls import reverse

                    url = reverse("logsheet:maintenance_issues")
                except Exception:
                    url = None

                # Notify each meister (with deduplication)
                for meister in meisters:
                    try:
                        existing = Notification.objects.filter(
                            user=meister.member, dismissed=False, message=message
                        )
                        if not existing.exists():
                            Notification.objects.create(
                                user=meister.member, message=message, url=url
                            )
                    except Exception as e:
                        import logging

                        logger = logging.getLogger(__name__)
                        logger.exception(
                            "Failed to create maintenance notification for meister %s: %s",
                            meister.member.pk if meister and meister.member else None,
                            str(e),
                        )


####################################################
# TowplaneChargeScheme model
####################################################
class TowplaneChargeScheme(models.Model):
    """The charging scheme for one towplane.

    A towplane has at most one scheme. It supports both simple per-altitude
    pricing and tiered pricing with a hookup fee: ``calculate_tow_cost`` adds
    to ``hookup_fee`` the cost of each active ``TowplaneChargeTier`` the
    release altitude climbs into, charged on the part of the tow inside that
    tier's band.

    When the scheme is inactive ``calculate_tow_cost`` returns ``None``, and
    ``Flight.tow_cost_calculated`` then has no price (``None``, unless the
    tow is free or waived); there is no other rate table to fall back on.
    The active tiers are cached on the instance the first time a cost is
    calculated, so later tier edits are not seen by that instance.
    """

    towplane = models.OneToOneField(
        "Towplane",
        on_delete=models.CASCADE,
        related_name="charge_scheme",
        help_text="The towplane this charging scheme applies to",
    )

    name = models.CharField(
        max_length=100,
        help_text="Descriptive name for this charging scheme (e.g., 'Pawnee Standard Rates')",
    )

    hookup_fee = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Fixed fee charged for any tow, regardless of altitude ($0 if none)",
    )

    is_active = models.BooleanField(
        default=True,
        help_text=(
            "If unchecked, no tow price is calculated for this towplane's tows; "
            "there is no fallback rate. Free and waived tows are still $0."
        ),
        db_index=True,
    )

    description = models.TextField(
        blank=True, help_text="Optional description of this pricing scheme"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["towplane__name"]
        verbose_name = "Towplane Charge Scheme"
        verbose_name_plural = "Towplane Charge Schemes"

    def __str__(self):
        return f"{self.towplane.name} - {self.name}"

    def calculate_tow_cost(self, altitude_feet):
        """
        Calculate the tow cost for the given altitude using this scheme's tiers.

        Args:
            altitude_feet (int): Release altitude in feet

        Returns:
            Decimal: Total tow cost including hookup fee and tiered charges
        """
        if not self.is_active or altitude_feet is None:
            return None

        total_cost = self.hookup_fee

        # Apply tiered pricing in order, cache active tiers to avoid N+1 queries
        if not hasattr(self, "_active_charge_tiers"):
            self._active_charge_tiers = list(
                self.charge_tiers.filter(is_active=True).order_by("altitude_start")
            )
        for tier in self._active_charge_tiers:
            # Calculate altitude range for this tier
            tier_start = tier.altitude_start
            tier_end = tier.altitude_end if tier.altitude_end else float("inf")

            # Skip if the flight altitude doesn't reach this tier
            if altitude_feet <= tier_start:
                continue

            # Calculate the actual altitude range that falls within this tier
            altitude_start_in_tier = max(tier_start, 0)
            altitude_end_in_tier = min(altitude_feet, tier_end)

            # Only charge if there's actual altitude in this tier
            if altitude_end_in_tier > altitude_start_in_tier:
                altitude_in_tier = altitude_end_in_tier - altitude_start_in_tier
                tier_cost = tier.calculate_cost(altitude_in_tier)
                total_cost += tier_cost

        return total_cost.quantize(Decimal("0.01"))


####################################################
# TowplaneChargeTier model
####################################################
class TowplaneChargeTier(models.Model):
    """A pricing tier within a ``TowplaneChargeScheme``.

    A tier covers the altitude band from ``altitude_start`` (inclusive) to
    ``altitude_end`` (exclusive; blank means no upper limit) and is charged
    according to ``rate_type``. For example:

    - 0-1000ft: $10 flat rate
    - 1000-2000ft: $5 per 1000ft
    - 2000ft and up: $3 per 1000ft

    The per-1000ft and per-100ft rates round a partial increment up, tier by
    tier, on the altitude inside that tier. A
    scheme cannot have two tiers with the same ``altitude_start``.
    ``clean()`` also rejects an end altitude at or below the start and a band
    that overlaps another tier of the same scheme, active or not; ``save()``
    does not call it.
    """

    RATE_TYPE_CHOICES = [
        ("flat", "Flat Rate (charge once for entire tier)"),
        ("per_1000ft", "Per 1000 feet (charge per 1000ft increment)"),
        ("per_100ft", "Per 100 feet (charge per 100ft increment)"),
    ]

    charge_scheme = models.ForeignKey(
        TowplaneChargeScheme,
        on_delete=models.CASCADE,
        related_name="charge_tiers",
        help_text="The charge scheme this tier belongs to",
    )

    altitude_start = models.PositiveIntegerField(
        help_text="Starting altitude for this tier (feet, inclusive)",
        validators=[MinValueValidator(0)],
    )

    altitude_end = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text="Ending altitude for this tier (feet, exclusive). Leave blank for unlimited.",
    )

    rate_type = models.CharField(
        max_length=20,
        choices=RATE_TYPE_CHOICES,
        default="per_1000ft",
        help_text="How to calculate charges for this altitude range",
    )

    rate_amount = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Rate amount in USD (interpretation depends on rate_type)",
    )

    is_active = models.BooleanField(
        default=True,
        help_text="If unchecked, this tier is ignored in calculations",
        db_index=True,
    )

    description = models.CharField(
        max_length=200,
        blank=True,
        help_text="Optional description (e.g., 'Base tow to pattern altitude')",
    )

    class Meta:
        ordering = ["charge_scheme", "altitude_start"]
        verbose_name = "Towplane Charge Tier"
        verbose_name_plural = "Towplane Charge Tiers"
        unique_together = ["charge_scheme", "altitude_start"]

    def __str__(self):
        end_str = f"-{self.altitude_end}" if self.altitude_end else "+"
        return f"{self.charge_scheme.towplane.name}: {self.altitude_start}{end_str}ft @ ${self.rate_amount} {self.rate_type}"

    def clean(self):
        """Validate tier altitude ranges and prevent overlapping tiers."""
        from django.core.exceptions import ValidationError

        if self.altitude_end is not None and self.altitude_end <= self.altitude_start:
            raise ValidationError("End altitude must be greater than start altitude")

        # Check for overlapping tiers within the same charge_scheme
        if self.charge_scheme_id:
            # Exclude self from the queryset if already saved
            overlapping_qs = self.charge_scheme.charge_tiers.exclude(pk=self.pk)
            # Treat None altitude_end as "open-ended" (infinity)
            this_start = self.altitude_start
            this_end = (
                self.altitude_end if self.altitude_end is not None else float("inf")
            )
            for tier in overlapping_qs:
                other_start = tier.altitude_start
                other_end = (
                    tier.altitude_end if tier.altitude_end is not None else float("inf")
                )
                # Overlap exists if ranges intersect
                if not (this_end <= other_start or this_start >= other_end):
                    raise ValidationError(
                        f"Tier altitude range {this_start}-{self.altitude_end or '∞'}ft overlaps with existing tier {other_start}-{tier.altitude_end or '∞'}ft"
                    )

    def calculate_cost(self, altitude_feet):
        """
        Calculate the cost for the given altitude within this tier.

        Args:
            altitude_feet (int): Altitude covered by this tier

        Returns:
            Decimal: Cost for this tier
        """
        if not self.is_active or altitude_feet <= 0:
            return Decimal("0.00")

        if self.rate_type == "flat":
            # Flat rate - charge once regardless of altitude within tier
            return self.rate_amount
        elif self.rate_type == "per_1000ft":
            # Per 1000ft - charge for each 1000ft increment
            increments = (altitude_feet + 999) // 1000  # Round up
            return self.rate_amount * increments
        elif self.rate_type == "per_100ft":
            # Per 100ft - charge for each 100ft increment
            increments = (altitude_feet + 99) // 100  # Round up
            return self.rate_amount * increments

        return Decimal("0.00")


####################################################
# LogsheetPayment model
####################################################
class LogsheetPayment(models.Model):
    """How one member settles their charges for a logsheet.

    There is at most one row per member per logsheet, covering all of that
    member's costs for the day (flights, towplane rental, miscellaneous
    charges); no amount is stored. The finances page creates a row for each
    member it allocates costs to. ``payment_method`` defaults to
    "On Account"; the finalize views refuse while a responsible member's
    method is empty.
    """

    logsheet = models.ForeignKey(
        Logsheet, on_delete=models.CASCADE, related_name="payments"
    )
    member = models.ForeignKey(
        Member, on_delete=models.CASCADE, related_name="logsheet_payments"
    )
    payment_method = models.CharField(
        max_length=10,
        choices=[
            ("account", "On Account"),
            ("check", "Check"),
            ("zelle", "Zelle"),
            ("cash", "Cash"),
        ],
        default="account",
        null=True,
        blank=True,
    )
    note = models.CharField(max_length=200, blank=True)

    class Meta:
        unique_together = ("logsheet", "member")

    def __str__(self):
        return f"{self.member} - {self.logsheet.log_date} ({self.payment_method or 'Unpaid'})"


class LogsheetGuestPayment(models.Model):
    """Settlement choice and responsible member for a guest flight."""

    PAYMENT_METHOD_CHOICES = [
        ("cash", "Cash"),
        ("check", "Check"),
        ("zelle", "Zelle"),
    ]

    logsheet = models.ForeignKey(
        Logsheet, on_delete=models.CASCADE, related_name="guest_payments"
    )
    flight = models.OneToOneField(
        "Flight", on_delete=models.CASCADE, related_name="guest_payment"
    )
    responsible_member = models.ForeignKey(
        Member,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guest_flight_payment_responsibilities",
    )
    guest_name = models.CharField(max_length=150)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method = models.CharField(
        max_length=10,
        choices=PAYMENT_METHOD_CHOICES,
        null=True,
        blank=True,
    )
    note = models.CharField(max_length=200, blank=True)

    def clean(self):
        super().clean()
        if self.flight_id and self.flight.logsheet_id != self.logsheet_id:
            raise ValidationError("Guest payment flight must belong to its logsheet.")
        # A zero amount is tolerated while the row is incomplete: the
        # finalization flow heals stale/zero rows to the authoritative
        # frozen flight total before posting (see
        # finalize_logsheet_financials). Once a payment method is selected
        # the row is intended to be complete and must carry a real amount;
        # finalization still enforces this for payable guest flights.
        if self.payment_method and self.amount <= 0:
            raise ValidationError("Guest payment amount must be greater than zero.")

    def __str__(self):
        return f"{self.guest_name} - {self.logsheet.log_date}"


####################################################
# LogsheetCloseout model
####################################################
class LogsheetCloseout(models.Model):
    """The duty officer's end-of-day write-up for a logsheet.

    When the duty officer is ready to finalize a logsheet, the closeout page
    lets them write up safety issues, equipment issues and a summary of the
    day's operations. This used to be done in an email, and emails get lost
    to time; keeping it here leaves a record that can be reviewed later
    without digging through the email archives.

    A logsheet has at most one closeout, created the first time the closeout
    page is opened.
    """

    logsheet = models.OneToOneField(
        Logsheet, on_delete=models.CASCADE, related_name="closeout"
    )
    safety_issues = HTMLField(blank=True)
    equipment_issues = HTMLField(blank=True)
    operations_summary = HTMLField(blank=True)


####################################################
# TowplaneCloseout model
####################################################
class TowplaneCloseout(models.Model):
    """End-of-day record for one towplane on one logsheet.

    There is at most one row per logsheet and towplane.

    ``save()`` fills in ``tach_time`` from ``end_tach - start_tach`` (never
    negative) only when ``tach_time`` is empty; it does not recompute an
    existing value when a reading changes.

    ``start_tach_auto_derived_from_roster`` and
    ``start_tach_manually_cleared`` track where ``start_tach`` came from, so
    the closeout views know whether they may seed it again from the
    ``LogsheetTowplane`` roster. When ``save()`` writes a ``start_tach`` that
    differs from the stored one, it clears the first flag and sets the second
    to whether the reading is now empty. It skips this when ``update_fields``
    omits ``start_tach`` or names ``start_tach_auto_derived_from_roster``,
    which is how the views set the flags themselves.

    Non-towing rental use is recorded in ``TowplaneRentalCharge`` rows.
    ``rental_hours_chargeable`` and ``rental_charged_to`` are the legacy
    single-renter fields and are used only when a closeout has no such rows.
    ``rental_cost`` is ``None`` when the towplane has no (or a zero) hourly
    rental rate or there are no rental hours.
    """

    logsheet = models.ForeignKey(
        Logsheet, on_delete=models.CASCADE, related_name="towplane_closeouts"
    )
    towplane = models.ForeignKey(Towplane, on_delete=models.CASCADE)
    start_tach_auto_derived_from_roster = models.BooleanField(
        default=False, editable=False
    )
    start_tach_manually_cleared = models.BooleanField(default=False, editable=False)
    start_tach = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    end_tach = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    tach_time = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True
    )
    fuel_added = models.DecimalField(
        max_digits=5, decimal_places=1, null=True, blank=True
    )
    rental_hours_chargeable = models.DecimalField(
        max_digits=4,
        decimal_places=1,
        blank=True,
        null=True,
        help_text="Hours of towplane use to be charged as rental (non-towing flights like sightseeing, flight reviews, retrieval).",
    )
    rental_charged_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Member to be charged for towplane rental time (if any).",
    )
    notes = HTMLField(blank=True)

    class Meta:
        unique_together = ("logsheet", "towplane")
        indexes = [
            models.Index(fields=["towplane", "logsheet"]),
        ]

    @property
    def total_rental_hours(self):
        """Sum of hours across all per-renter charge rows, falling back to the legacy column."""
        charges = list(self.rental_charges.all())
        if charges:
            return sum((charge.hours for charge in charges), Decimal("0"))
        # Fallback: legacy single-renter column (pre-migration data)
        if (
            self.rental_hours_chargeable is not None
            and self.rental_hours_chargeable > 0
        ):
            return self.rental_hours_chargeable
        return Decimal("0")

    @property
    def rental_cost(self):
        """
        Calculate rental cost for non-towing towplane usage.

        Prefers per-renter charge rows (TowplaneRentalCharge); falls back to
        the legacy rental_hours_chargeable column for pre-migration data.

        Performance note:
        Accesses self.towplane.hourly_rental_rate, which will trigger a database query
        if the towplane relation is not prefetched. For best performance, especially in
        financial views or loops, use select_related('towplane') when querying
        TowplaneCloseout objects.
        """
        rate = self.towplane.hourly_rental_rate if self.towplane else None
        if not rate:
            return None

        hours = self.total_rental_hours
        if hours is None or hours <= 0:
            return None
        return hours * rate

    @property
    def rental_cost_display(self):
        """Display formatted rental cost."""
        cost = self.rental_cost
        return f"${cost:.2f}" if cost is not None else "—"

    def __str__(self):
        return f"{self.towplane.n_number} on {self.logsheet.log_date}"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if (
            self.pk
            and (update_fields is None or "start_tach" in update_fields)
            and "start_tach_auto_derived_from_roster" not in (update_fields or ())
        ):
            previous_start_tach = (
                type(self)
                .objects.filter(pk=self.pk)
                .values_list("start_tach", flat=True)
                .first()
            )
            if previous_start_tach != self.start_tach:
                self.start_tach_auto_derived_from_roster = False
                self.start_tach_manually_cleared = self.start_tach is None
                if update_fields is not None:
                    update_fields = set(update_fields)
                    update_fields.update(
                        {
                            "start_tach_auto_derived_from_roster",
                            "start_tach_manually_cleared",
                        }
                    )
                    kwargs["update_fields"] = update_fields

        # Auto-compute elapsed tach when start/end readings are present.
        derived_tach_time = False
        if (
            self.tach_time is None
            and self.start_tach is not None
            and self.end_tach is not None
        ):
            start_tach = Decimal(str(self.start_tach))
            end_tach = Decimal(str(self.end_tach))
            elapsed_tach = max(end_tach - start_tach, Decimal("0.00"))
            self.tach_time = elapsed_tach.quantize(
                Decimal("0.01"),
                rounding=ROUND_HALF_UP,
            )
            derived_tach_time = True

        if derived_tach_time and kwargs.get("update_fields") is not None:
            update_fields = set(kwargs["update_fields"])
            update_fields.add("tach_time")
            kwargs["update_fields"] = update_fields

        super().save(*args, **kwargs)


####################################################
# LogsheetTowplane model
####################################################
class LogsheetTowplane(models.Model):
    """A towplane on the day's roster for a logsheet.

    Tracks which towplanes are expected to fly, the tow pilot scheduled on
    each, and the tach reading at the start of the day. This is the "start of
    operations" record, distinct from ``TowplaneCloseout``, which captures
    the end-of-day readings (end tach, fuel, notes, rental charges). There is
    at most one row per logsheet and towplane.

    The model does not fill in ``start_tach`` itself. The views pre-populate
    it from the most recent earlier ``TowplaneCloseout.end_tach``, which
    ``get_last_end_tach`` and ``get_last_end_tach_map`` look up.
    """

    logsheet = models.ForeignKey(
        Logsheet,
        on_delete=models.CASCADE,
        related_name="scheduled_towplanes",
    )
    towplane = models.ForeignKey(Towplane, on_delete=models.CASCADE)
    tow_pilot = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="logsheet_towplane_assignments",
        limit_choices_to={"towpilot": True},
        help_text="Tow pilot scheduled on this towplane for the day.",
    )
    start_tach = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Starting tach reading for the day. Pre-populated from the "
        "prior flying day's ending tach when the row is first created.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("logsheet", "towplane")
        ordering = ["towplane__n_number"]
        indexes = [
            models.Index(fields=["towplane", "logsheet"]),
        ]

    def __str__(self):
        return f"{self.towplane.n_number} @ {self.logsheet}"

    @staticmethod
    def get_last_end_tach(towplane, before_date=None):
        """Return the most recent non-null ``end_tach`` from prior closeouts.

        ``before_date`` is exclusive: rows with
        ``logsheet.log_date >= before_date`` are ignored. If ``before_date``
        is ``None``, all prior closeouts are considered.

        Returns a ``Decimal`` (or ``None`` if no prior end-tach exists).
        """
        qs = TowplaneCloseout.objects.filter(towplane=towplane).exclude(
            end_tach__isnull=True
        )
        if before_date is not None:
            qs = qs.filter(logsheet__log_date__lt=before_date)
        value = (
            qs.order_by("-logsheet__log_date", "-pk")
            .values_list("end_tach", flat=True)
            .first()
        )
        return value

    @staticmethod
    def get_last_end_tach_map(towplanes, before_date=None):
        """Return the latest prior end tach keyed by towplane primary key.

        The correlated subquery keeps the create pages to one database query
        instead of issuing one closeout query per towplane.
        """
        from django.db.models import OuterRef, Subquery

        closeout_qs = TowplaneCloseout.objects.filter(
            towplane=OuterRef("pk"),
            end_tach__isnull=False,
        )
        if before_date is not None:
            closeout_qs = closeout_qs.filter(logsheet__log_date__lt=before_date)

        return dict(
            towplanes.annotate(
                last_end_tach=Subquery(
                    closeout_qs.order_by("-logsheet__log_date", "-pk").values(
                        "end_tach"
                    )[:1]
                )
            ).values_list("pk", "last_end_tach")
        )


####################################################
# TowplaneRentalCharge model
####################################################
class TowplaneRentalCharge(models.Model):
    """One member's share of a towplane's non-towing rental time.

    Each row belongs to a ``TowplaneCloseout`` and a closeout has at most one
    row per member. This replaces the legacy single-renter
    ``rental_charged_to`` / ``rental_hours_chargeable`` pair on the closeout,
    so several members can share the rental, each with their own hours.

    ``cost`` is ``hours`` times the towplane's ``hourly_rental_rate``, or
    ``None`` when the towplane has no (or a zero) rate.
    """

    closeout = models.ForeignKey(
        TowplaneCloseout,
        on_delete=models.CASCADE,
        related_name="rental_charges",
    )
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="towplane_rental_charges",
    )
    hours = models.DecimalField(
        max_digits=4,
        decimal_places=1,
        validators=[MinValueValidator(Decimal("0.0"))],
        help_text="Hours of non-towing usage charged to this member.",
    )
    notes = HTMLField(blank=True)

    class Meta:
        ordering = ["member__last_name", "member__first_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["closeout", "member"],
                name="unique_rental_charge_per_closeout_member",
            ),
        ]

    @property
    def cost(self):
        """Per-renter cost = hours * towplane hourly rental rate (or None)."""
        rate = (
            self.closeout.towplane.hourly_rental_rate
            if self.closeout.towplane
            else None
        )
        if not rate:
            return None
        return self.hours * rate

    @property
    def cost_display(self):
        cost = self.cost
        return f"${cost:.2f}" if cost is not None else "—"

    def __str__(self):
        return f"{self.member} – {self.hours} h rental ({self.closeout})"


####################################################
# MaintenanceIssue model
####################################################
class MaintenanceIssue(models.Model):
    """A reported maintenance problem with a glider or towplane.

    An issue is open until ``resolved`` and may ground the aircraft
    (``grounded``); ``Glider.is_grounded`` and ``Towplane.is_grounded`` read
    the unresolved grounding issues. Issues are reported by members and are
    also raised automatically by ``Logsheet.save`` at finalization.

    ``save()`` overwrites ``report_date`` with the logsheet's date whenever a
    logsheet is linked. Otherwise an empty ``report_date`` defaults to the
    current date in the club's configured timezone (``get_club_today()``,
    which is the UTC date when no timezone is configured) and a supplied one
    is kept. The model does not require an aircraft; the report form does.

    Saving also notifies people through signals in ``logsheet/signals.py``:
    the aircraft's meisters when an issue is created (e-mail and in-app) or
    becomes resolved (in-app), and the active tow pilots when a towplane
    issue is created. ``can_be_resolved_by`` allows
    superusers and the ``AircraftMeister`` members of the affected aircraft.
    """

    def save(self, *args, **kwargs):
        # Imported here, as the other siteconfig imports in this module are.
        from siteconfig.timezone_utils import get_club_today

        # Set report_date to logsheet.log_date if available, else the club's
        # local date (not the UTC date, which differs around midnight).
        if self.logsheet and self.logsheet.log_date:
            self.report_date = self.logsheet.log_date
        elif not self.report_date:
            self.report_date = get_club_today()
        super().save(*args, **kwargs)

    glider = models.ForeignKey(
        "logsheet.Glider", null=True, blank=True, on_delete=models.CASCADE
    )
    towplane = models.ForeignKey(
        "logsheet.Towplane", null=True, blank=True, on_delete=models.CASCADE
    )
    reported_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True)
    report_date = models.DateField()
    logsheet = models.ForeignKey(
        "Logsheet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="maintenance_issues",
    )

    description = models.TextField()
    grounded = models.BooleanField(default=False)
    resolved = models.BooleanField(default=False)
    resolution_notes = models.TextField(blank=True)
    resolved_by = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="resolved_maintenance",
    )
    resolved_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-report_date"]

    def __str__(self):
        aircraft = self.glider or self.towplane
        label = f"{aircraft}"
        return f"{label} - {'Grounded' if self.grounded else 'Open'} - {self.description[:40]}"

    def can_be_resolved_by(self, user):
        if user.is_superuser:
            return True
        if self.glider and user.id in self.glider.aircraftmeister_set.values_list(
            "member_id", flat=True
        ):
            return True
        if self.towplane and user.id in self.towplane.aircraftmeister_set.values_list(
            "member_id", flat=True
        ):
            return True
        return False


class DeadlineType(models.TextChoices):
    ANNUAL = "annual", "Annual Inspection"
    CONDITION = "condition", "Condition Inspection"
    PARACHUTE = "parachute", "Parachute Repack"
    TRANSPONDER = "transponder", "Transponder Inspection"
    LETTER = "letter", "Program Letter"


DEADLINE_TYPES = [
    ("annual", "Annual Inspection"),
    ("condition", "Condition Inspection"),
    ("parachute", "Parachute Repack"),
    ("transponder", "Transponder Inspection"),
    ("letter", "Program Letter"),
]


DEADLINE_TYPES = DeadlineType.choices


####################################################
# MaintenanceDeadline model
####################################################
class MaintenanceDeadline(models.Model):
    """A dated maintenance deadline for a glider or towplane.

    ``description`` is the kind of deadline, one of ``DeadlineType`` (annual
    inspection, parachute repack and so on). A database constraint requires
    at least one of ``glider`` and ``towplane``. The model has no recurrence
    logic.
    """

    glider = models.ForeignKey(Glider, on_delete=models.CASCADE, blank=True, null=True)
    towplane = models.ForeignKey(
        Towplane, on_delete=models.CASCADE, blank=True, null=True
    )
    description = models.CharField(max_length=32, choices=DeadlineType)
    due_date = models.DateField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(glider__isnull=True, towplane__isnull=True),
                name="maintenance_deadline_must_have_aircraft",
            )
        ]

    @property
    def description_label(self) -> str:
        # Pylance-friendly label without relying on Django’s dynamic get_*_display
        try:
            return str(DeadlineType(self.description).label)
        except ValueError:
            return str(self.description)  # fallback if legacy/unknown value sneaks in

    def __str__(self):
        aircraft = self.glider or self.towplane
        return f"{aircraft} - {self.description_label} due {self.due_date:%Y-%m-%d}"


####################################################
# AircraftMeister model
####################################################
class AircraftMeister(models.Model):
    """Assigns a member responsibility for a glider or towplane.

    Meisters may resolve maintenance issues on their aircraft (see
    ``MaintenanceIssue.can_be_resolved_by``), are notified about those
    issues, and, like webmasters, may update the aircraft's maintenance
    deadlines. The model does not require an aircraft to be set.
    """

    glider = models.ForeignKey(Glider, null=True, blank=True, on_delete=models.CASCADE)
    towplane = models.ForeignKey(
        Towplane, null=True, blank=True, on_delete=models.CASCADE
    )
    member = models.ForeignKey(Member, on_delete=models.CASCADE)

    def __str__(self):
        aircraft = self.glider or self.towplane
        return f"{self.member} – {aircraft}"


####################################################
# OilUnit / OilAddition models
#
# Dated oil top-up history for towplanes (issue #1224).
# Top-ups are logbook events only: recording one NEVER changes
# ``next_oil_change_due`` or the oil-change status of the towplane.
#

# Maximum quantity supported by OilAddition.quantity (max_digits=5,
# decimal_places=1).
OIL_ADDITION_QUANTUM = Decimal(10) ** (-1)
OIL_ADDITION_MAX_QUANTITY = Decimal(10) ** (5 - 1) - OIL_ADDITION_QUANTUM


class OilUnit(models.TextChoices):
    US_QUARTS = "usqt", "US quarts"
    LITERS = "L", "Liters"


class StaleCloseoutOilEntry(Exception):
    """A closeout oil entry_id was already consumed and no longer matches.

    Raised by CloseoutOilReceipt.record() when a submitted entry_id has a
    receipt but the corresponding OilAddition is missing or differs from the
    submitted details — i.e. the addition was edited or deleted since the
    form was rendered, so the submission must be rejected.
    """


class CloseoutOilReceipt(models.Model):
    """Remember a consumed oil submission ID even if the addition is deleted.

    The primary key mirrors OilAddition.closeout_entry_id: submitting oil
    from the towplane closeout form writes one receipt per hidden entry_id,
    so the same submission can never create a second addition — even after
    the first one is deleted.
    """

    id = models.UUIDField(primary_key=True, editable=False)
    consumed_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def record(cls, entry_id, details):
        """Create the oil addition for a fresh closeout *entry_id*.

        *details* maps OilAddition field names to the submitted values.
        Returns True when the addition was created, or False when the
        entry_id was consumed before with byte-identical details (an
        idempotent replay that must not create a second addition). Raises
        StaleCloseoutOilEntry when the entry_id was consumed but the
        addition is gone or its details differ.

        Callers should run this inside a transaction: on the stale path the
        receipt write for this entry_id must be discarded along with any
        earlier entries in the same submission.
        """
        _, created = cls.objects.get_or_create(pk=entry_id)
        if created:
            OilAddition.objects.create(closeout_entry_id=entry_id, **details)
            return True
        try:
            entry = OilAddition.objects.get(closeout_entry_id=entry_id)
        except OilAddition.DoesNotExist:
            entry = None
        if entry is None or any(
            getattr(entry, field) != value for field, value in details.items()
        ):
            raise StaleCloseoutOilEntry(entry_id)
        return False


class OilAddition(models.Model):
    """A record of oil added to a towplane.

    Stores the club-local ``date``, the ``quantity`` and its ``unit``, and
    optionally the tach reading at the time and a note. ``entered_by`` is who
    recorded the top-up and ``updated_by`` who last corrected it.
    """

    # Set only for additions submitted from the towplane closeout form. The
    # same value is stored as CloseoutOilReceipt.id so a consumed submission
    # cannot be replayed after this row is deleted.
    closeout_entry_id = models.UUIDField(
        null=True,
        blank=True,
        unique=True,
        editable=False,
        help_text="Closeout submission ID; matches CloseoutOilReceipt.id.",
    )
    towplane = models.ForeignKey(
        Towplane, on_delete=models.CASCADE, related_name="oil_additions"
    )
    date = models.DateField(help_text="Date oil was added (club local date).")
    quantity = models.DecimalField(max_digits=5, decimal_places=1)
    unit = models.CharField(max_length=4, choices=OilUnit)
    tach_at_time = models.DecimalField(
        max_digits=8,
        decimal_places=1,
        null=True,
        blank=True,
        help_text="Optional tach reading at the time of the top-up.",
    )
    note = models.CharField(max_length=500, blank=True)
    entered_by = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="oil_additions_entered",
        help_text="Member who recorded this top-up.",
    )
    updated_by = models.ForeignKey(
        Member,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="oil_additions_updated",
        help_text="Member who last corrected this top-up (if any).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        tach = f" @ tach {self.tach_at_time}" if self.tach_at_time is not None else ""
        return f"{self.towplane}: {self.quantity} {self.get_unit_display()}{tach} on {self.date}"


####################################################
# MemberCharge model
####################################################
class MemberCharge(models.Model):
    """A miscellaneous charge to a member, outside the flight costs.

    Covers merchandise, services and fees from the ``ChargeableItem``
    catalog: aerotow retrieve fees charged by tach time (issue #66) and
    items such as t-shirts and logbooks (issue #413).

    ``save()`` copies the catalog price into ``unit_price`` when none is set,
    so later catalog price changes do not alter the charge, and always
    recomputes ``total_price`` as quantity times unit price, rounded to the
    cent. It raises ``ValidationError`` for a fractional quantity when the
    item does not allow one.

    ``is_locked`` is true once the linked logsheet is finalized. The model
    does not enforce the lock: the admin refuses to change or delete a locked
    charge, and the add and delete views refuse a finalized logsheet. A
    catalog item cannot be deleted while charges refer to it.
    """

    member = models.ForeignKey(
        Member,
        on_delete=models.CASCADE,
        related_name="misc_charges",
        help_text="Member being charged",
    )
    chargeable_item = models.ForeignKey(
        "siteconfig.ChargeableItem",
        on_delete=models.PROTECT,
        help_text="Item or service being charged",
    )
    quantity = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Quantity (supports decimals for tach time, e.g., 1.8 hours)",
    )
    unit_price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Price per unit at time of charge (snapshot, won't change if catalog price updates)",
    )
    total_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Total charge (quantity × unit_price)",
    )
    date = models.DateField(
        default=date.today,
        help_text="Date the charge was applied",
    )
    logsheet = models.ForeignKey(
        "Logsheet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="member_charges",
        help_text="Optional link to logsheet (charges tied to finalized logsheets are locked)",
    )
    notes = models.TextField(
        blank=True,
        help_text="Optional notes about this charge",
    )
    entered_by = models.ForeignKey(
        Member,
        on_delete=models.SET_NULL,
        null=True,
        related_name="charges_entered",
        help_text="Member who entered this charge",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Member Charge"
        verbose_name_plural = "Member Charges"
        ordering = ["-date", "-created_at"]
        indexes = [
            models.Index(fields=["member", "date"]),
            models.Index(fields=["logsheet"]),
        ]

    # clean() method removed as validation is redundant with required field constraints.
    def save(self, *args, **kwargs):
        """Auto-calculate total_price and snapshot unit_price if not set."""
        # Snapshot the price from the catalog item if not already set
        if self.unit_price is None and self.chargeable_item:
            self.unit_price = self.chargeable_item.price

        # Validate decimal quantity constraint (Issue #66, #413)
        if self.chargeable_item and not self.chargeable_item.allows_decimal_quantity:
            # Check if quantity has decimal places
            if self.quantity % 1 != 0:
                from django.core.exceptions import ValidationError

                raise ValidationError(
                    f"Decimal quantities are not allowed for {self.chargeable_item.name}. "
                    f"Please enter a whole number."
                )

        # Calculate total
        if self.quantity and self.unit_price:
            self.total_price = (self.quantity * self.unit_price).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            self.total_price = Decimal("0.00")

        super().save(*args, **kwargs)

    def __str__(self):
        # Use getattr to safely handle edge cases where chargeable_item might be None
        # (e.g., during deletion cascades or inconsistent model states)
        item_name = getattr(self.chargeable_item, "name", "Unknown Item")
        return f"{self.member} - {item_name} (${self.total_price})"

    @property
    def is_locked(self):
        """Charges tied to finalized logsheets cannot be edited."""
        return self.logsheet and self.logsheet.finalized
