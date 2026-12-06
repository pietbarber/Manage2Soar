"""
Utility functions for towplane operations.
"""

from logsheet.models import Towplane


def get_relevant_towplanes(logsheet):
    """
    Get all towplanes that need closeout forms for this logsheet.

    This includes:
    - Towplanes used for towing (have flights on this logsheet)
    - Towplanes with existing closeouts (manual additions for rentals)
    - Self-Launch towplane ONLY if used with club-owned gliders (for Hobbs tracking)

    Excludes:
    - WINCH and OTHER virtual towplanes (never need closeout)
    - SELF when only used with privately-owned gliders

    Note: this is the display/relevance set for the closeout page. The
    subset that actually blocks finalization is
    get_towplanes_requiring_closeout_data().

    Args:
        logsheet: Logsheet instance to find towplanes for

    Returns:
        QuerySet: Towplanes that need closeout forms
    """
    from django.db.models import Exists, OuterRef, Q

    # Build a single optimized query that:
    # 1. Gets towplanes used in flights or with existing closeouts
    # 2. Excludes WINCH and OTHER (never need closeout)
    # 3. For SELF, only include if used with club-owned gliders
    # Subquery: Check if SELF towplane has flights with club-owned gliders
    club_glider_flights = logsheet.flights.filter(
        towplane=OuterRef("pk"), glider__club_owned=True
    )

    # Get all towplanes used in flights or with existing closeouts
    towplanes = Towplane.objects.filter(
        Q(flight__logsheet=logsheet)
        | Q(towplanecloseout__logsheet=logsheet)
        | Q(logsheettowplane__logsheet=logsheet)
    ).distinct()

    # Exclude WINCH and OTHER (always)
    towplanes = towplanes.exclude(n_number__iregex=r"^(WINCH|OTHER)$")

    # For SELF, only include if used with club-owned gliders
    # Non-virtual towplanes are included automatically
    towplanes = towplanes.filter(
        Q(~Q(n_number__iexact="SELF"))  # Include all non-SELF towplanes
        | Q(n_number__iexact="SELF")
        & Q(Exists(club_glider_flights))  # SELF only with club gliders
    )

    return towplanes


def get_towplanes_requiring_closeout_data(logsheet):
    """
    Get the towplanes that must have closeout data (tach times or fuel)
    before the logsheet can be finalized.

    A towplane requires closeout data when it either:
    - was used in a flight on this logsheet, or
    - carries positive rental charges on this logsheet, mirroring
      TowplaneCloseout.total_rental_hours: a per-renter
      TowplaneRentalCharge row with positive hours, or — only when no
      per-renter rows exist — positive legacy rental_hours_chargeable.

    A towplane appearing only via a stale closeout row or a roster row
    (no flight, no rental) does not block finalization. See issue #1122.

    This is a subset of get_relevant_towplanes(), so the WINCH/OTHER and
    private-only SELF exclusions are preserved.

    Args:
        logsheet: Logsheet instance to find towplanes for

    Returns:
        QuerySet: Towplanes that must have closeout data to finalize
    """
    from logsheet.models import TowplaneCloseout, TowplaneRentalCharge

    required_ids = set(logsheet.flights.values_list("towplane_id", flat=True))
    required_ids.discard(None)

    # Rental charges: per-renter rows with positive hours
    required_ids.update(
        TowplaneRentalCharge.objects.filter(
            closeout__logsheet=logsheet, hours__gt=0
        ).values_list("closeout__towplane_id", flat=True)
    )

    # Rental charges: legacy single-renter column, applied only when no
    # per-renter rows override it (mirrors total_rental_hours)
    required_ids.update(
        TowplaneCloseout.objects.filter(
            logsheet=logsheet,
            rental_hours_chargeable__gt=0,
            rental_charges__isnull=True,
        ).values_list("towplane_id", flat=True)
    )

    return get_relevant_towplanes(logsheet).filter(pk__in=required_ids)
