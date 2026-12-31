"""Forms and formsets for the logsheet pages, plus shared member queries.

They cover flight entry, logsheet creation, duty crew, the closeout page
(towplane closeouts, rental charges, oil), the towplane roster, maintenance
issues, member charges and commercial tickets. No form here overrides
``save``. ``FlightForm`` validates a commercial ride's ticket number against
the ticket's state but does not change the ticket; ``logsheet.views`` links
and redeems it.

``FlightForm``, ``CreateLogsheetForm`` and ``LogsheetDutyCrewForm`` put
advisory messages on ``self.warnings`` during ``clean``. These are not form
errors and do not make the form invalid.

``validate_glider_availability``, ``get_active_members`` and
``get_active_members_with_role`` are plain functions that other modules
import too (``logsheet.views``, ``logsheet.signals``). The two member
queries filter on membership status and do not look at ``Member.is_active``.
"""

import logging
from typing import Optional
from uuid import uuid4

from django import forms
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Exists, OuterRef, Q
from django.forms import BaseModelFormSet, modelformset_factory
from tinymce.widgets import TinyMCE

from logsheet.models import Glider, MaintenanceIssue, Towplane
from logsheet.utils.aircraft import get_available_gliders
from members.models import Member
from members.utils.membership import get_active_membership_statuses
from siteconfig.models import MembershipStatus, SiteConfiguration
from siteconfig.utils import get_member_name_ordering

from .models import (
    OIL_ADDITION_QUANTUM,
    Airfield,
    CommercialTicket,
    Flight,
    Logsheet,
    LogsheetCloseout,
    LogsheetTowplane,
    MemberCharge,
    OilAddition,
    OilUnit,
    TowplaneCloseout,
    TowplaneRentalCharge,
)


def validate_glider_availability(flight, glider, launch_time, landing_time=None):
    """
    Validates that a glider is not double-booked for overlapping flight times.

    Args:
        flight: The Flight instance being validated (can be None for new flights)
        glider: The Glider instance
        launch_time: The proposed launch time
        landing_time: The proposed landing time (can be None for open-ended flights)

    Returns:
        None if validation passes

    Raises:
        ValidationError: If glider is already scheduled for overlapping time
    """
    if not glider or not launch_time:
        return

    # Get the logsheet and date
    logsheet = getattr(flight, "logsheet", None) if flight else None
    if not logsheet or not hasattr(logsheet, "log_date") or logsheet.log_date is None:
        return

    # Find other flights with same glider on same date
    flights_qs = Flight.objects.filter(
        glider=glider, logsheet__log_date=logsheet.log_date
    )
    if flight and flight.pk:
        flights_qs = flights_qs.exclude(pk=flight.pk)

    # Check for overlaps with each existing flight
    for other in flights_qs:
        other_launch = other.launch_time
        other_landing = other.landing_time

        # Skip flights without launch times
        if not other_launch:
            continue

        # If both have landing times, check for overlap
        if landing_time and other_landing:
            if launch_time < other_landing and landing_time > other_launch:
                raise ValidationError(
                    f"This glider is already scheduled for another flight (ID {other.pk}) from {other_launch} to {other_landing}."
                )
        # If this flight has no landing, it is still airborne after launch,
        # so it conflicts whenever it launches before the other flight lands.
        # The boundary (launch_time == other_landing) is allowed: the glider
        # is on the ground by the time this flight departs.
        elif not landing_time and other_landing:
            if launch_time < other_landing:
                raise ValidationError(
                    f"This glider is already airborne in another flight (ID {other.pk}) from {other_launch} to {other_landing}."
                )
        # If other flight has no landing, check for overlap
        elif landing_time and not other_landing:
            if landing_time > other_launch:
                raise ValidationError(
                    f"This glider is already airborne in another flight (ID {other.pk}) starting at {other_launch}."
                )
        # If neither has landing time, both are open-ended
        elif not landing_time and not other_landing:
            raise ValidationError(
                f"This glider is already airborne in another open-ended flight (ID {other.pk}) starting at {other_launch}."
            )


_NO_SITE_CONFIG = object()


def _member_name_ordering(site_config=_NO_SITE_CONFIG):
    if site_config is _NO_SITE_CONFIG:
        return get_member_name_ordering()
    if site_config is None:
        return ("last_name", "first_name")
    return get_member_name_ordering(site_config)


def get_active_members_with_role(
    role_flag: Optional[str] = None, site_config=_NO_SITE_CONFIG
):
    active_statuses = get_active_membership_statuses()
    qs = Member.objects.filter(membership_status__in=active_statuses)
    if role_flag:
        qs = qs.filter(**{role_flag: True})
    return qs.order_by(*_member_name_ordering(site_config))


def get_active_members(site_config=_NO_SITE_CONFIG):
    active_statuses = get_active_membership_statuses()
    return Member.objects.filter(membership_status__in=active_statuses).order_by(
        *_member_name_ordering(site_config)
    )


# FlightForm
# This form is used to handle the creation and editing of Flight model instances.
# It includes fields for launch and landing times, pilot, instructor, glider, towplane, tow pilot, release altitude, passenger, and cost-splitting details.
# Widgets are customized for better user experience:
# - TimeInput widgets for "launch_time" and "landing_time" with "time" input type and "form-control" class.
# - Select widgets for dropdown fields like "pilot", "instructor", "glider", "tow_pilot", "towplane", "release_altitude", "passenger", and "split_type" with "form-select" class.
# - TextInput widgets for "passenger_name" with a placeholder and "form-control" class.
# The __init__ method customizes querysets for specific fields:
# - Filters active towplanes for "towplane".
# - Filters members who are instructors for "instructor".
# - Filters members who are tow pilots for "tow_pilot".
# - Filters active members for "split_with", ordered by last name.
# Additionally, if the form is for a new instance, the "launch_time" field is pre-filled with the current local time.
class FlightForm(forms.ModelForm):
    commercial_ride = forms.BooleanField(required=False)
    available_ticket = forms.ChoiceField(
        required=False,
        choices=[("", "Select available ticket")],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    ticket_number = forms.CharField(max_length=50, required=False)

    def clean(self):
        cleaned_data = super().clean() or {}
        glider = cleaned_data.get("glider")
        launch_time = cleaned_data.get("launch_time")
        landing_time = cleaned_data.get("landing_time")
        # Use logsheet passed during form initialization, or fall back to instance
        logsheet = self.logsheet or getattr(self.instance, "logsheet", None)

        # Prevent landing time earlier than launch time
        if launch_time and landing_time:
            if landing_time < launch_time:
                raise forms.ValidationError(
                    "Landing time cannot be earlier than launch time."
                )

        # Validate member role conflicts
        pilot = cleaned_data.get("pilot")
        instructor = cleaned_data.get("instructor")
        passenger = cleaned_data.get("passenger")
        tow_pilot = cleaned_data.get("tow_pilot")

        if pilot and instructor and pilot == instructor:
            raise forms.ValidationError(
                "The same member cannot be both pilot and instructor on the same flight."
            )

        if pilot and passenger and pilot == passenger:
            raise forms.ValidationError(
                "The same member cannot be both pilot and passenger on the same flight."
            )

        if instructor and passenger and instructor == passenger:
            raise forms.ValidationError(
                "The same member cannot be both instructor and passenger on the same flight."
            )

        if pilot and tow_pilot and pilot == tow_pilot:
            raise forms.ValidationError(
                "The same member cannot be both pilot and tow pilot on the same flight."
            )

        # Validate glider availability using the utility function
        # Set the logsheet on the instance for the validation function
        if self.instance and not getattr(self.instance, "logsheet", None) and logsheet:
            self.instance.logsheet = logsheet
        validate_glider_availability(self.instance, glider, launch_time, landing_time)

        # Business Rule: Check if tow pilot is scheduled for this day (Issue #110)
        if tow_pilot and logsheet:
            scheduled_tow_pilots = []
            if logsheet.tow_pilot:
                scheduled_tow_pilots.append(logsheet.tow_pilot)
            if logsheet.surge_tow_pilot:
                scheduled_tow_pilots.append(logsheet.surge_tow_pilot)

            if scheduled_tow_pilots and tow_pilot not in scheduled_tow_pilots:
                # Initialize warnings list if it doesn't exist
                if not hasattr(self, "warnings"):
                    self.warnings = []

                scheduled_names = ", ".join(
                    [pilot.get_full_name() for pilot in scheduled_tow_pilots]
                )
                self.warnings.append(
                    f"⚠️ {tow_pilot.get_full_name()} is not on the scheduled tow pilot list for this day. "
                    f"Scheduled tow pilots: {scheduled_names}. "
                    f"This may be intentional (e.g., emergency replacement, brief tow during break), "
                    f"but please verify this is correct."
                )

        commercial_ride = cleaned_data.get("commercial_ride")
        ticket_number = (cleaned_data.get("ticket_number") or "").strip()
        selected_ticket_number = (cleaned_data.get("available_ticket") or "").strip()

        if (
            selected_ticket_number
            and ticket_number
            and selected_ticket_number != ticket_number
        ):
            self.add_error(
                "ticket_number",
                "Choose either the available ticket dropdown or manual ticket number, not both.",
            )

        resolved_ticket_number = selected_ticket_number or ticket_number
        cleaned_data["ticket_number"] = resolved_ticket_number

        if commercial_ride:
            config = getattr(self, "site_config", None)
            if not config or not config.commercial_rides_enabled:
                self.add_error(
                    "commercial_ride",
                    "Commercial rides are disabled in site configuration.",
                )

            if not resolved_ticket_number:
                self.add_error(
                    "ticket_number",
                    "Ticket number is required for commercial rides.",
                )

            if pilot and pilot.glider_rating != "commercial":
                self.add_error(
                    "pilot",
                    "Commercial rides require a pilot with a commercial glider rating.",
                )

            if passenger:
                self.add_error(
                    "passenger",
                    "Commercial rides use ticket IDs and cannot have a member passenger.",
                )

            if (cleaned_data.get("passenger_name") or "").strip():
                self.add_error(
                    "passenger_name",
                    "Commercial rides use ticket IDs and cannot have passenger name text.",
                )

            if resolved_ticket_number:
                ticket = CommercialTicket.objects.filter(
                    ticket_number=resolved_ticket_number
                ).first()
                if not ticket:
                    self.add_error(
                        "ticket_number",
                        "Ticket number does not exist.",
                    )
                elif ticket.status == CommercialTicket.Status.REFUNDED:
                    self.add_error(
                        "ticket_number",
                        "Refunded tickets cannot be used for flights.",
                    )
                elif (
                    ticket.status == CommercialTicket.Status.REDEEMED
                    and ticket.flight_id is None
                ):
                    self.add_error(
                        "ticket_number",
                        CommercialTicket.REDEEMED_FLIGHT_DELETED_MESSAGE,
                    )
                elif (
                    ticket.status == CommercialTicket.Status.REDEEMED
                    and ticket.flight_id != self.instance.pk
                ):
                    self.add_error(
                        "ticket_number",
                        "Ticket is already redeemed by a different flight.",
                    )
                elif (
                    ticket.status == CommercialTicket.Status.AVAILABLE
                    and ticket.flight_id not in {None, self.instance.pk}
                ):
                    self.add_error(
                        "ticket_number",
                        "Ticket is already reserved by a different pending flight.",
                    )

            if self.instance.pk:
                try:
                    existing_ride = self.instance.commercial_ride_record
                except ObjectDoesNotExist:
                    existing_ride = None

                is_launched = bool(
                    cleaned_data.get("launch_time") or self.instance.launch_time
                )
                if (
                    existing_ride
                    and resolved_ticket_number != existing_ride.ticket.ticket_number
                    and is_launched
                ):
                    self.add_error(
                        "ticket_number",
                        "Launched commercial flights cannot change ticket number.",
                    )
        else:
            if resolved_ticket_number:
                self.add_error(
                    "ticket_number",
                    "Enable Commercial Ride before entering a ticket number.",
                )
            if self.instance.pk:
                try:
                    existing_ride = self.instance.commercial_ride_record
                except ObjectDoesNotExist:
                    existing_ride = None
                is_launched = bool(
                    cleaned_data.get("launch_time") or self.instance.launch_time
                )
                if existing_ride and is_launched:
                    self.add_error(
                        "commercial_ride",
                        "Launched commercial flights cannot be converted to regular flights.",
                    )

        return cleaned_data

    class Meta:
        model = Flight
        fields = [
            "commercial_ride",
            "launch_time",
            "landing_time",
            "pilot",
            "instructor",
            "glider",
            "towplane",
            "tow_pilot",
            "release_altitude",
            "passenger",
            "passenger_name",
            "is_retrieve",
            "free_tow",
            "free_rental",
        ]
        widgets = {
            "launch_time": forms.TimeInput(
                attrs={"type": "time", "class": "form-control timeinput"}
            ),
            "landing_time": forms.TimeInput(
                attrs={"type": "time", "class": "form-control timeinput"}
            ),
            "pilot": forms.Select(attrs={"class": "form-select"}),
            "instructor": forms.Select(attrs={"class": "form-select"}),
            "glider": forms.Select(attrs={"class": "form-select"}),
            "tow_pilot": forms.Select(attrs={"class": "form-select"}),
            "towplane": forms.Select(attrs={"class": "form-select"}),
            "release_altitude": forms.Select(attrs={"class": "form-select"}),
            "launch_time": forms.TextInput(
                attrs={"type": "text", "class": "form-control"}
            ),
            "landing_time": forms.TextInput(
                attrs={"type": "text", "class": "form-control"}
            ),
            "passenger": forms.Select(attrs={"class": "form-select"}),
            "passenger_name": forms.TextInput(
                attrs={"placeholder": "If not a member", "class": "form-control"}
            ),
            "is_retrieve": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "free_tow": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "free_rental": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, **kwargs):
        # Extract logsheet parameter for validation
        self.logsheet = kwargs.pop("logsheet", None)
        available_gliders = kwargs.pop("available_gliders", None)
        super().__init__(*args, **kwargs)
        # Ensure launch_time and landing_time are always formatted as HH:MM (no seconds)
        for field_name in ["launch_time", "landing_time"]:
            value = self.initial.get(field_name) or getattr(
                self.instance, field_name, None
            )
            if value:
                # value may be a datetime.time or string
                if hasattr(value, "strftime"):
                    self.initial[field_name] = value.strftime("%H:%M")
                elif isinstance(value, str) and len(value) >= 5:
                    self.initial[field_name] = value[:5]

        # Build role-specific member groups for today's roster, active members, and
        # inactive members. The day roster is derived from reservations, saved
        # flights, and accepted/confirmed instruction slots.
        config = SiteConfiguration.objects.first()
        self.site_config = config
        if config is None:
            from django.core.exceptions import ImproperlyConfigured

            raise ImproperlyConfigured(
                "Site configuration is missing. Please contact an administrator to set up the required configuration."
            )
        name_ordering = get_member_name_ordering(config)
        active_statuses = get_active_membership_statuses()
        pilot_eligible_statuses = set(
            MembershipStatus.objects.filter(can_be_pilot=True).values_list(
                "name", flat=True
            )
        )
        passenger_eligible_statuses = set(
            MembershipStatus.objects.filter(can_be_passenger=True).values_list(
                "name", flat=True
            )
        )
        roster_member_ids = set()
        if self.logsheet:
            from duty_roster.models import GliderReservation, InstructionSlot

            roster_member_ids.update(
                GliderReservation.objects.filter(
                    date=self.logsheet.log_date,
                    status__in=("confirmed", "completed"),
                ).values_list("member_id", flat=True)
            )
            for role_name in ("pilot", "instructor", "tow_pilot", "passenger"):
                roster_member_ids.update(
                    self.logsheet.flights.exclude(
                        **{f"{role_name}__isnull": True}
                    ).values_list(f"{role_name}_id", flat=True)
                )
            instruction_slots = InstructionSlot.objects.filter(
                assignment__date=self.logsheet.log_date,
                status="confirmed",
            )
            for student_id, instructor_id in instruction_slots.values_list(
                "student_id", "instructor_id"
            ):
                roster_member_ids.add(student_id)
                if instructor_id:
                    roster_member_ids.add(instructor_id)

        visiting_status = config.visiting_pilot_status or "Affiliate Member"
        visiting_enabled = config.visiting_pilot_enabled and bool(
            config.visiting_pilot_status
        )

        def set_member_groups(field_name, *, passenger=False):
            # The existing-assignment exception applies ONLY to persisted
            # flight assignments (``self.instance``).  A value supplied via
            # ``initial`` (e.g. the scheduled tow pilot in ``add_flight``)
            # must NOT bypass the status / visiting eligibility filters: it may
            # preselect an otherwise-eligible choice, but it must not make a
            # disallowed member selectable on GET and then reject that same
            # selection on POST.  ``initial`` therefore only preselects
            # otherwise-eligible choices.
            current_member_id = getattr(self.instance, f"{field_name}_id", None)

            members = Member.objects.exclude(membership_status="Deceased")

            if field_name == "instructor":
                # Retain the saved instructor in the role filter even if their
                # ``instructor`` flag or "Instructor" status was later removed,
                # so the unchanged value stays editable (mirrors the unchanged
                # assignment exception in ``validate_member_for_role``).  The
                # Deceased exclusion on ``members`` is retained.
                role_filter = Q(instructor=True) | Q(membership_status="Instructor")
                if current_member_id:
                    role_filter |= Q(pk=current_member_id)
                members = members.filter(role_filter)
            elif field_name == "tow_pilot":
                role_filter = Q(towpilot=True)
                if current_member_id:
                    role_filter |= Q(pk=current_member_id)
                members = members.filter(role_filter)

            if passenger:
                selectable_statuses = passenger_eligible_statuses
                selectable_filter = Q(membership_status__in=selectable_statuses)
            elif field_name == "pilot":
                selectable_statuses = pilot_eligible_statuses
                selectable_filter = Q(membership_status__in=selectable_statuses)
            else:
                selectable_statuses = set(active_statuses) | {
                    visiting_status,
                    "Inactive",
                }
                selectable_filter = Q(membership_status__in=selectable_statuses)
                if field_name == "instructor":
                    selectable_filter |= Q(membership_status="Instructor")

            # Apply the disabled-visiting exclusion to every participant field
            # BEFORE adding the existing-assignment exception, so a display
            # preference (visiting pilots off) cannot be bypassed by roster /
            # flight / instruction membership to make a disabled-visiting
            # member eligible in any role.
            if not visiting_enabled:
                selectable_filter &= ~Q(membership_status=visiting_status)

            if current_member_id:
                selectable_filter |= Q(pk=current_member_id)

            # Filter eligibility and member groups in SQL instead of evaluating a
            # broad Member queryset and repeatedly filtering the result in Python.
            # Keep only fields used by Member.__str__ and the choice labels.
            selectable = members.filter(selectable_filter).only(
                "pk",
                "first_name",
                "last_name",
                "nickname",
                "middle_initial",
                "name_suffix",
                "membership_status",
                "home_club",
            )

            def ordered(queryset):
                return queryset.order_by(*name_ordering)

            today_members = []
            if config.show_today_roster_group and roster_member_ids:
                today_members = list(
                    ordered(selectable.filter(pk__in=roster_member_ids))
                )
            today_ids = {member.pk for member in today_members}
            remaining = (
                selectable.exclude(pk__in=today_ids) if today_ids else selectable
            )

            active_members = list(
                ordered(
                    remaining.filter(membership_status__in=active_statuses).exclude(
                        membership_status=visiting_status
                    )
                )
            )
            visiting_members = (
                list(ordered(remaining.filter(membership_status=visiting_status)))
                if visiting_enabled
                else []
            )
            # When visiting pilots are disabled, the base filter excludes the
            # visiting status for every role. If the current assignment IS a
            # visiting member, retain it in the visiting group so the existing
            # selection stays editable and the validation queryset keeps it
            # (otherwise an unchanged value is rejected and unrelated flight
            # edits are blocked).
            #
            # Query ``remaining`` (not the full ``Member`` queryset) so a saved
            # visiting participant that is ALREADY in Today's Roster via the
            # existing-assignment exception is not added a second time to the
            # visiting group. ``remaining`` excludes those members while still
            # preserving the Deceased exclusion inherited from ``members``.
            if (
                not visiting_enabled
                and current_member_id
                and current_member_id not in {m.pk for m in visiting_members}
            ):
                current_visiting = (
                    remaining.filter(
                        pk=current_member_id, membership_status=visiting_status
                    )
                    .only(
                        "pk",
                        "first_name",
                        "last_name",
                        "nickname",
                        "middle_initial",
                        "name_suffix",
                        "membership_status",
                        "home_club",
                    )
                    .first()
                )
                if current_visiting:
                    visiting_members.append(current_visiting)
            inactive_members = list(
                ordered(
                    remaining.exclude(membership_status__in=active_statuses).exclude(
                        membership_status=visiting_status
                    )
                )
            )

            groups = []
            if today_members:
                groups.append(
                    ("Today’s Roster", [(m.pk, str(m)) for m in today_members])
                )
            if active_members:
                label = "Active Members"
                if field_name == "instructor":
                    label = "Active Instructors"
                elif field_name == "tow_pilot":
                    label = "Active Tow Pilots"
                groups.append((label, [(m.pk, str(m)) for m in active_members]))
            if visiting_members:
                label = "Visiting Pilots"
                if field_name == "instructor":
                    label = "Visiting Instructors"
                elif field_name == "tow_pilot":
                    label = "Visiting Tow Pilots"
                groups.append(
                    (
                        label,
                        [
                            (m.pk, f"{m} ({m.home_club or 'Unknown Club'})")
                            for m in visiting_members
                        ],
                    )
                )
            if inactive_members:
                label = "Inactive Members" if not passenger else "Not Active Members"
                if field_name == "instructor":
                    label = "Inactive Instructors"
                elif field_name == "tow_pilot":
                    label = "Inactive Tow Pilots"
                groups.append((label, [(m.pk, str(m)) for m in inactive_members]))

            # ModelChoiceField validates against its queryset separately from
            # optgroup choices. Include only the group members plus the existing
            # value, allowing an old inactive selection to remain editable.
            group_ids = {
                member_id
                for _label, options in groups
                for member_id, _display in options
            }
            self.fields[field_name].choices = [("", "-------")] + groups
            self.fields[field_name].queryset = Member.objects.filter(pk__in=group_ids)

        set_member_groups("pilot")
        set_member_groups("instructor")
        set_member_groups("tow_pilot")
        set_member_groups("passenger", passenger=True)

        # Split with field removed for issue #165

        # Custom towplane sort: club-owned active first, then others, with optgroup labels
        self.fields["towplane"].choices = get_towplane_closeout_choices()
        # Optionally, add a visual divider for winch/self-launch if needed
        # (Assumes these are represented as special Towplane objects or handled elsewhere)

        # Custom glider sort: club two-seaters, club one-seaters, private active, inactive
        gliders = (
            get_available_gliders() if available_gliders is None else available_gliders
        )

        def glider_sort_key(g):
            # 0 for club-owned, active, two-seater; 1 for all others
            return 0 if g.club_owned and g.is_active and g.seats == 2 else 1

        gliders_sorted = sorted(gliders, key=glider_sort_key)
        self.fields["glider"].choices = [(g.pk, str(g)) for g in gliders_sorted]

        # Simple sequential altitude choices (0-7000 in 100ft steps)
        # Include empty choice "----" to allow clearing the value (None)
        self.fields["release_altitude"].choices = [
            ("", "----"),  # Allow None/blank for flights that haven't set altitude yet
        ] + [(alt, f"{alt} ft") for alt in range(0, 7100, 100)]

        # Removed glider_obj pilot auto-selection logic for clarity and to avoid undefined variable

        if self.instance and self.instance.pk:
            self.fields["commercial_ride"].initial = bool(self.instance.commercial_ride)
            try:
                existing_ride = self.instance.commercial_ride_record
            except ObjectDoesNotExist:
                existing_ride = None
            if existing_ride:
                self.fields["ticket_number"].initial = (
                    existing_ride.ticket.ticket_number
                )
                self.fields["available_ticket"].initial = (
                    existing_ride.ticket.ticket_number
                )

        existing_ticket_number = (
            self.fields["ticket_number"].initial
            if self.fields["ticket_number"].initial
            else ""
        )
        available_choices = [("", "Select available ticket")]
        available_tickets = CommercialTicket.objects.filter(
            status=CommercialTicket.Status.AVAILABLE,
            flight__isnull=True,
        ).order_by("ticket_number")
        available_choices.extend(
            (ticket.ticket_number, ticket.ticket_number) for ticket in available_tickets
        )

        if existing_ticket_number and existing_ticket_number not in {
            choice[0] for choice in available_choices
        }:
            available_choices.append(
                (existing_ticket_number, f"{existing_ticket_number} (current)")
            )

        self.fields["available_ticket"].choices = available_choices


# CreateLogsheetForm
# This form is used to handle the creation of Logsheet model instances. It includes fields for log date, airfield, duty crew roles, and the default towplane. The form ensures that only one logsheet exists for a specific date and airfield combination.

# Widgets:
# - "log_date": DateInput widget with "date" input type and "form-control" class for selecting the log date.
# - "airfield": Select widget with "form-select" class, pre-filtered to show only active airfields, ordered by name.
# - Dropdown fields for duty crew roles ("duty_officer", "assistant_duty_officer", "duty_instructor", "surge_instructor", "tow_pilot", "surge_tow_pilot") and "default_towplane" are styled with the "form-select" class.


# Methods:
#    - `clean`: Validates that a logsheet does not already exist for the selected date and airfield. Raises a ValidationError if a duplicate is found.
#    - `__init__`:
#        - Initializes the form with filtered querysets for dropdown fields:
#        - Filters active airfields for "airfield".
#        - Filters members based on their roles for duty crew fields (e.g., duty officer, instructor, tow pilot).
#        - Orders members by last name for better usability.
#        - Orders towplanes by name and n_number.
#        - Sets the default airfield to "KFRR" if it exists.
#        - Applies consistent widget styles for dropdown fields.
class CreateLogsheetForm(forms.ModelForm):
    class Meta:
        model = Logsheet
        fields = [
            "log_date",
            "airfield",
            "duty_officer",
            "assistant_duty_officer",
            "duty_instructor",
            "surge_instructor",
            "tow_pilot",
            "surge_tow_pilot",
            "default_towplane",
        ]
        widgets = {
            "log_date": forms.DateInput(
                attrs={"type": "date", "class": "form-control"}
            ),
        }

    def clean(self):
        cleaned_data = super().clean() or {}
        log_date = cleaned_data.get("log_date")
        airfield = cleaned_data.get("airfield")
        duty_officer = cleaned_data.get("duty_officer")
        duty_instructor = cleaned_data.get("duty_instructor")
        surge_instructor = cleaned_data.get("surge_instructor")
        tow_pilot = cleaned_data.get("tow_pilot")
        surge_tow_pilot = cleaned_data.get("surge_tow_pilot")

        # Initialize warnings list
        if not hasattr(self, "warnings"):
            self.warnings = []

        # Check if logsheet already exists for this date and airfield
        if log_date and airfield:
            if Logsheet.objects.filter(log_date=log_date, airfield=airfield).exists():
                raise ValidationError(
                    "A logsheet for this date and airfield already exists."
                )

        # PROHIBITIONS: Prevent instructor from being the same as surge instructor
        if duty_instructor and surge_instructor and duty_instructor == surge_instructor:
            raise ValidationError(
                "The instructor and surge instructor cannot be the same person."
            )

        # PROHIBITIONS: Prevent tow pilot from being the same as surge tow pilot
        if tow_pilot and surge_tow_pilot and tow_pilot == surge_tow_pilot:
            raise ValidationError(
                "The tow pilot and surge tow pilot cannot be the same person."
            )

        # WARNINGS: Check for dual-role assignments that are allowed but noteworthy
        if duty_officer and duty_instructor and duty_officer == duty_instructor:
            self.warnings.append(
                f"⚠️ {duty_officer.get_full_name()} is serving as both Duty Officer and Instructor. "
                f"This has historical precedent but may impact operational efficiency."
            )

        if duty_officer and tow_pilot and duty_officer == tow_pilot:
            self.warnings.append(
                f"⚠️ {duty_officer.get_full_name()} is serving as both Duty Officer and Tow Pilot. "
                f"Please ensure adequate coverage for both responsibilities."
            )

        return cleaned_data

    def __init__(self, *args, **kwargs):
        # Accept a special kwarg for duty_assignment_date
        duty_assignment_date = kwargs.pop("duty_assignment_date", None)
        from datetime import date

        super().__init__(*args, **kwargs)

        # Set initial log_date to today if not already set
        if not self.fields["log_date"].initial:
            self.fields["log_date"].initial = date.today()
        self.fields["log_date"].widget.attrs.update({"class": "form-control"})
        self.fields["airfield"].queryset = Airfield.objects.filter(
            is_active=True
        ).order_by("name")
        self.fields["airfield"].widget.attrs.update({"class": "form-select"})

        default_airfield = Airfield.objects.filter(identifier="KFRR").first()
        if default_airfield:
            self.fields["airfield"].initial = default_airfield

        # Setup filtered querysets for each duty crew role
        self.fields["duty_officer"].queryset = get_active_members_with_role(
            "duty_officer"
        )
        self.fields["assistant_duty_officer"].queryset = get_active_members_with_role(
            "assistant_duty_officer"
        )
        self.fields["duty_instructor"].queryset = get_active_members_with_role(
            "instructor"
        )
        self.fields["surge_instructor"].queryset = get_active_members_with_role(
            "instructor"
        )
        self.fields["tow_pilot"].queryset = get_active_members_with_role("towpilot")
        self.fields["surge_tow_pilot"].queryset = get_active_members_with_role(
            "towpilot"
        )
        self.fields["default_towplane"].queryset = Towplane.objects.filter(
            is_active=True
        ).order_by("name", "n_number")

        # If a duty assignment exists for this date, prepopulate fields
        if duty_assignment_date:
            try:
                from duty_roster.models import DutyAssignment

                assignment = DutyAssignment.objects.filter(
                    date=duty_assignment_date
                ).first()
                if assignment:
                    self.fields["duty_officer"].initial = assignment.duty_officer_id
                    self.fields["assistant_duty_officer"].initial = (
                        assignment.assistant_duty_officer_id
                    )
                    self.fields["duty_instructor"].initial = assignment.instructor_id
                    self.fields["surge_instructor"].initial = (
                        assignment.surge_instructor_id
                    )
                    self.fields["tow_pilot"].initial = assignment.tow_pilot_id
                    self.fields["surge_tow_pilot"].initial = (
                        assignment.surge_tow_pilot_id
                    )
            except Exception as e:
                logging.warning(
                    f"Failed to set initial values from duty assignment: {e}"
                )

        # Optional: set widget styles for dropdowns
        for name in [
            "duty_officer",
            "assistant_duty_officer",
            "duty_instructor",
            "surge_instructor",
            "tow_pilot",
            "surge_tow_pilot",
            "default_towplane",
        ]:
            self.fields[name].required = False
            self.fields[name].widget.attrs.update({"class": "form-select"})

        # Set dynamic labels for duty crew fields using siteconfig
        try:
            config = SiteConfiguration.objects.first()
        except Exception:
            config = None
        if config:
            self.fields["duty_officer"].label = (
                config.duty_officer_title or "Duty Officer"
            )
            self.fields["assistant_duty_officer"].label = (
                config.assistant_duty_officer_title or "Assistant Duty Officer"
            )
            self.fields["duty_instructor"].label = (
                config.instructor_title or "Instructor"
            )
            self.fields["surge_instructor"].label = (
                config.surge_instructor_title or "Surge Instructor"
            )
            self.fields["tow_pilot"].label = config.towpilot_title or "Tow Pilot"
            self.fields["surge_tow_pilot"].label = (
                config.surge_towpilot_title or "Surge Tow Pilot"
            )


######################################################
# LogsheetCloseoutForm
#
# Handles the editing of logsheet closeout reports.
# Allows the duty officer to enter safety issues, equipment issues,
# and a summary of operations for the day's flights.
#
# Fields:
# - safety_issues: Text field (TinyMCE rich text).
# - equipment_issues: Text field (TinyMCE rich text).
# - operations_summary: Text field (TinyMCE rich text).
#
# Widgets:
# - TinyMCE editor is used for all fields for better formatting.
#


class LogsheetCloseoutForm(forms.ModelForm):
    class Meta:
        model = LogsheetCloseout
        fields = ["safety_issues", "equipment_issues", "operations_summary"]
        widgets = {
            "safety_issues": TinyMCE(mce_attrs={"height": 200}),
            "equipment_issues": TinyMCE(mce_attrs={"height": 200}),
            "operations_summary": TinyMCE(mce_attrs={"height": 500}),
        }


######################################################
# LogsheetDutyCrewForm
#
# Allows updating the assigned duty crew for a given logsheet.
# Covers duty officer, assistant duty officer, duty instructors, and tow pilots.
#
# Fields:
# - duty_officer
# - assistant_duty_officer
# - duty_instructor
# - surge_instructor
# - tow_pilot
# - surge_tow_pilot
#
# Standard form with default select dropdowns.
#


class LogsheetDutyCrewForm(forms.ModelForm):
    def clean(self):
        cleaned_data = super().clean() or {}
        duty_officer = cleaned_data.get("duty_officer")
        duty_instructor = cleaned_data.get("duty_instructor")
        surge_instructor = cleaned_data.get("surge_instructor")
        tow_pilot = cleaned_data.get("tow_pilot")
        surge_tow_pilot = cleaned_data.get("surge_tow_pilot")

        # Initialize warnings list
        if not hasattr(self, "warnings"):
            self.warnings = []

        duty_officer_label = self.fields["duty_officer"].label
        duty_instructor_label = self.fields["duty_instructor"].label
        tow_pilot_label = self.fields["tow_pilot"].label

        # Note: Duty officer and instructor are intentionally optional (Issue #1044).
        # Clubs have ad-hoc days with no formal duty officer and days with no
        # instructor present. Finalization surfaces a soft warning instead of a
        # hard block; the tow-pilot requirement is enforced in the view.
        # (Previously a hard "Duty Officer is required" check lived here, but it
        # relied on `self.instance.logsheet`, which does not exist on a Logsheet,
        # so it never fired. Removed as dead code.)

        # PROHIBITIONS: Prevent instructor from being the same as surge instructor
        if duty_instructor and surge_instructor and duty_instructor == surge_instructor:
            raise ValidationError(
                "The instructor and surge instructor cannot be the same person."
            )

        # PROHIBITIONS: Prevent tow pilot from being the same as surge tow pilot
        if tow_pilot and surge_tow_pilot and tow_pilot == surge_tow_pilot:
            raise ValidationError(
                "The tow pilot and surge tow pilot cannot be the same person."
            )

        # WARNINGS: Check for dual-role assignments that are allowed but noteworthy
        if duty_officer and duty_instructor and duty_officer == duty_instructor:
            self.warnings.append(
                f"⚠️ {duty_officer.get_full_name()} is serving as both "
                f"{duty_officer_label} and {duty_instructor_label}. "
                f"This has historical precedent but may impact operational efficiency."
            )

        if duty_officer and tow_pilot and duty_officer == tow_pilot:
            self.warnings.append(
                f"⚠️ {duty_officer.get_full_name()} is serving as both "
                f"{duty_officer_label} and {tow_pilot_label}. "
                f"Please ensure adequate coverage for both responsibilities."
            )

        return cleaned_data

    def __init__(self, *args, **kwargs):
        site_config = kwargs.pop("site_config", _NO_SITE_CONFIG)
        super().__init__(*args, **kwargs)
        if site_config is _NO_SITE_CONFIG:
            site_config = SiteConfiguration.objects.first()
        # Restrict all duty crew dropdowns to active members, alphabetized by last and first name
        self.fields["duty_officer"].queryset = get_active_members_with_role(
            "duty_officer", site_config=site_config
        )
        self.fields["assistant_duty_officer"].queryset = get_active_members_with_role(
            "assistant_duty_officer", site_config=site_config
        )
        self.fields["duty_instructor"].queryset = get_active_members_with_role(
            "instructor", site_config=site_config
        )
        self.fields["surge_instructor"].queryset = get_active_members_with_role(
            "instructor", site_config=site_config
        )
        self.fields["tow_pilot"].queryset = get_active_members_with_role(
            "towpilot", site_config=site_config
        )
        self.fields["surge_tow_pilot"].queryset = get_active_members_with_role(
            "towpilot", site_config=site_config
        )

        if site_config:
            self.fields["duty_officer"].label = (
                site_config.duty_officer_title or "Duty Officer"
            )
            self.fields["assistant_duty_officer"].label = (
                site_config.assistant_duty_officer_title or "Assistant Duty Officer"
            )
            self.fields["duty_instructor"].label = (
                site_config.instructor_title or "Instructor"
            )
            self.fields["surge_instructor"].label = (
                site_config.surge_instructor_title or "Surge Instructor"
            )
            self.fields["tow_pilot"].label = site_config.towpilot_title or "Tow Pilot"
            self.fields["surge_tow_pilot"].label = (
                site_config.surge_towpilot_title or "Surge Tow Pilot"
            )
        else:
            self.fields["duty_officer"].label = "Duty Officer"
            self.fields["assistant_duty_officer"].label = "Assistant Duty Officer"
            self.fields["duty_instructor"].label = "Instructor"
            self.fields["surge_instructor"].label = "Surge Instructor"
            self.fields["tow_pilot"].label = "Tow Pilot"
            self.fields["surge_tow_pilot"].label = "Surge Tow Pilot"

    class Meta:
        model = Logsheet
        fields = [
            "duty_officer",
            "assistant_duty_officer",
            "duty_instructor",
            "surge_instructor",
            "tow_pilot",
            "surge_tow_pilot",
        ]
        widgets = {
            "duty_officer": forms.Select(attrs={"class": "form-select"}),
            "assistant_duty_officer": forms.Select(attrs={"class": "form-select"}),
            "duty_instructor": forms.Select(attrs={"class": "form-select"}),
            "surge_instructor": forms.Select(attrs={"class": "form-select"}),
            "tow_pilot": forms.Select(attrs={"class": "form-select"}),
            "surge_tow_pilot": forms.Select(attrs={"class": "form-select"}),
        }


######################################################
# TowplaneCloseoutFormSet
#
# A formset for entering end-of-day towplane closeout data.
# Allows editing multiple TowplaneCloseout entries at once, including
# tachometer readings, fuel added, and operational notes.
#
# Fields:
# - towplane
# - start_tach
# - end_tach
# - fuel_added
# - notes
#
# Widgets:
# - TinyMCE editor used for the 'notes' field.
#


# TowplaneCloseoutForm with optgroup logic for towplane field
class CloseoutOilForm(forms.Form):
    entry_id = forms.UUIDField(required=False, initial=uuid4, widget=forms.HiddenInput)
    quantity = OilAddition._meta.get_field("quantity").formfield(
        label="Oil added",
        required=False,
        min_value=OIL_ADDITION_QUANTUM,
        widget=forms.NumberInput(
            attrs={"class": "form-control", "placeholder": "Quantity"}
        ),
    )
    unit = forms.ChoiceField(
        choices=OilUnit.choices,
        label="Oil unit",
        initial=OilUnit.US_QUARTS,
        required=False,
        widget=forms.Select(
            attrs={"class": "form-select w-auto", "aria-label": "Oil unit"}
        ),
    )
    tach_at_time = OilAddition._meta.get_field("tach_at_time").formfield(
        label="Tach when oil was added",
        min_value=0,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    note = OilAddition._meta.get_field("note").formfield(
        label="Oil note", widget=forms.TextInput(attrs={"class": "form-control"})
    )

    def clean(self):
        cleaned_data = super().clean() or {}
        if cleaned_data.get("quantity") is not None:
            if not cleaned_data.get("unit") and "unit" not in self.errors:
                self.add_error("unit", "Choose a unit.")
            if not cleaned_data.get("entry_id") and "entry_id" not in self.errors:
                self.add_error("entry_id", "Reload the closeout before recording oil.")
        elif "quantity" not in self.errors and (
            cleaned_data.get("tach_at_time") is not None or cleaned_data.get("note")
        ):
            self.add_error("quantity", "Enter how much oil was added.")
        return cleaned_data


class TowplaneCloseoutForm(forms.ModelForm):
    class Meta:
        model = TowplaneCloseout
        fields = [
            "towplane",
            "start_tach",
            "end_tach",
            "fuel_added",
            "notes",
        ]
        widgets = {
            "start_tach": forms.NumberInput(attrs={"class": "form-control"}),
            "end_tach": forms.NumberInput(attrs={"class": "form-control"}),
            "fuel_added": forms.NumberInput(attrs={"class": "form-control"}),
            "notes": TinyMCE(mce_attrs={"height": 300}),
        }

    def __init__(self, *args, **kwargs):
        towplane_choices = kwargs.pop("towplane_choices", None)
        allow_oil_entry = kwargs.pop("allow_oil_entry", False)
        super().__init__(*args, **kwargs)

        if towplane_choices is None:
            towplane_choices = get_towplane_closeout_choices()
        self.fields["towplane"].choices = towplane_choices
        if allow_oil_entry and self.instance.pk:
            towplane = self.instance.towplane
            if towplane.is_active and not towplane.is_virtual:
                self.oil_towplane = towplane
                self.oil_form = CloseoutOilForm(
                    self.data if self.is_bound else None,
                    prefix=f"{self.prefix}-oil",
                )


def get_towplane_closeout_choices():
    """Build the eligible towplane choices with one maintenance query."""
    towplanes = list(
        Towplane.objects.filter(is_active=True)
        .annotate(
            has_unresolved_grounding=Exists(
                MaintenanceIssue.objects.filter(
                    towplane=OuterRef("pk"), grounded=True, resolved=False
                )
            )
        )
        .filter(has_unresolved_grounding=False)
        .order_by("name")
    )
    club_towplanes = sorted(
        [tp for tp in towplanes if tp.club_owned], key=lambda tp: tp.name
    )
    other_towplanes = sorted(
        [tp for tp in towplanes if not tp.club_owned], key=lambda tp: tp.name
    )
    choices = []
    if club_towplanes:
        choices.append(("Club towplanes", [(tp.pk, str(tp)) for tp in club_towplanes]))
    if other_towplanes:
        choices.append(("Other", [(tp.pk, str(tp)) for tp in other_towplanes]))
    return choices


TowplaneCloseoutFormSet = modelformset_factory(
    TowplaneCloseout,
    form=TowplaneCloseoutForm,
    extra=0,
)


def get_roster_towplane_options():
    """Return eligible towplanes once for the closeout roster dropdowns."""
    towplane_queryset = (
        Towplane.objects.filter(is_active=True)
        .annotate(
            has_unresolved_grounding=Exists(
                MaintenanceIssue.objects.filter(
                    towplane=OuterRef("pk"), grounded=True, resolved=False
                )
            )
        )
        .filter(has_unresolved_grounding=False)
    )
    for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
        towplane_queryset = towplane_queryset.exclude(n_number__iexact=virtual_n_number)
    return [
        (towplane.name, towplane.n_number, towplane.pk, str(towplane))
        for towplane in towplane_queryset.order_by("name", "n_number")
    ]


######################################################
# LogsheetTowplaneForm + LogsheetTowplaneFormSet
#
# Day-level towplane roster captured at logsheet creation:
# which planes are scheduled, the expected tow pilot, and
# the starting tach reading (pre-filled from prior day's end tach).
#
# The formset is used in both the create-logsheet flow and the
# closeout flow (where the pilot assignment can be adjusted mid-day).
#


class LogsheetTowplaneForm(forms.ModelForm):
    class Meta:
        model = LogsheetTowplane
        fields = ["towplane", "tow_pilot", "start_tach"]
        widgets = {
            "start_tach": forms.NumberInput(
                attrs={
                    "type": "number",
                    "step": "0.01",
                    "min": "0",
                    "class": "form-control form-control-sm",
                    "style": "max-width: 8rem;",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        allow_grounded_instance = kwargs.pop("allow_grounded_instance", False)
        site_config = kwargs.pop("site_config", _NO_SITE_CONFIG)
        towplane_options = kwargs.pop("towplane_options", None)
        tow_pilot_options = kwargs.pop("tow_pilot_options", None)
        super().__init__(*args, **kwargs)
        if site_config is _NO_SITE_CONFIG:
            site_config = SiteConfiguration.objects.first()
        if towplane_options is not None and not self.is_bound:
            towplane_queryset = Towplane.objects.none()
        else:
            towplane_queryset = (
                Towplane.objects.filter(is_active=True)
                .annotate(
                    has_unresolved_grounding=Exists(
                        MaintenanceIssue.objects.filter(
                            towplane=OuterRef("pk"), grounded=True, resolved=False
                        )
                    )
                )
                .filter(has_unresolved_grounding=False)
            )
            if self.instance.pk and self.instance.towplane_id:
                towplane_queryset = (
                    Towplane.objects.filter(
                        Q(is_active=True) | Q(pk=self.instance.towplane_id)
                    )
                    .annotate(
                        has_unresolved_grounding=Exists(
                            MaintenanceIssue.objects.filter(
                                towplane=OuterRef("pk"), grounded=True, resolved=False
                            )
                        )
                    )
                    .filter(
                        Q(has_unresolved_grounding=False)
                        | (
                            Q(pk=self.instance.towplane_id)
                            if allow_grounded_instance
                            else Q(pk=None)
                        )
                    )
                )
            for virtual_n_number in Towplane.VIRTUAL_N_NUMBERS:
                towplane_queryset = towplane_queryset.exclude(
                    n_number__iexact=virtual_n_number
                )
        self.fields["towplane"].queryset = towplane_queryset.order_by(
            "name", "n_number"
        )
        self.fields["towplane"].widget.attrs.update(
            {"class": "form-select form-select-sm"}
        )
        if towplane_options is not None:
            options = towplane_options
            option_ids = {option[2] for option in options}
            if self.instance.pk and self.instance.towplane_id not in option_ids:
                towplane = self.instance.towplane
                options = sorted(
                    [
                        *options,
                        (towplane.name, towplane.n_number, towplane.pk, str(towplane)),
                    ],
                    key=lambda option: (option[0], option[1]),
                )
            self.fields["towplane"].choices = [
                ("", self.fields["towplane"].empty_label),
                *((towplane_id, label) for _, _, towplane_id, label in options),
            ]

        if tow_pilot_options is not None and not self.is_bound:
            tow_pilot_queryset = Member.objects.none()
        else:
            tow_pilot_queryset = get_active_members_with_role(
                "towpilot", site_config=site_config
            )
            if self.instance.pk and self.instance.tow_pilot_id:
                tow_pilot_queryset = (
                    tow_pilot_queryset
                    | Member.objects.filter(pk=self.instance.tow_pilot_id)
                ).distinct()
        self.fields["tow_pilot"].queryset = tow_pilot_queryset.order_by(
            *_member_name_ordering(site_config)
        )
        if tow_pilot_options is not None:
            options = tow_pilot_options
            option_ids = {option[1] for option in options}
            if (
                self.instance.pk
                and self.instance.tow_pilot_id
                and self.instance.tow_pilot_id not in option_ids
            ):
                member = self.instance.tow_pilot
                options = sorted(
                    [
                        *options,
                        (
                            tuple(
                                getattr(member, field)
                                for field in _member_name_ordering(site_config)
                            ),
                            member.pk,
                            str(member),
                        ),
                    ],
                    key=lambda option: option[0],
                )
            self.fields["tow_pilot"].choices = [
                ("", "—"),
                *((member_id, label) for _, member_id, label in options),
            ]
        # Use the configurable tow-pilot role title (SiteConfiguration) so the
        # roster label stays consistent with the duty crew form.
        self.fields["tow_pilot"].label = (
            site_config.towpilot_title if site_config else None
        ) or "Tow Pilot"
        self.fields["tow_pilot"].empty_label = "—"
        self.fields["tow_pilot"].required = False
        self.fields["tow_pilot"].widget.attrs.update(
            {"class": "form-select form-select-sm"}
        )
        self.fields["start_tach"].required = False


class LogsheetTowplaneBaseFormSet(BaseModelFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return

        seen_towplanes = set()
        for form in self.forms:
            if form.cleaned_data.get("DELETE"):
                continue
            towplane = form.cleaned_data.get("towplane")
            if not towplane:
                continue
            if towplane.pk in seen_towplanes:
                raise forms.ValidationError(
                    "Each towplane may appear only once in the roster."
                )
            seen_towplanes.add(towplane.pk)


LogsheetTowplaneFormSet = modelformset_factory(
    LogsheetTowplane,
    form=LogsheetTowplaneForm,
    formset=LogsheetTowplaneBaseFormSet,
    extra=1,
    can_delete=True,
)


def rental_enabled(site_config=_NO_SITE_CONFIG) -> bool:
    """Return True if the SiteConfiguration allows towplane rental charges."""
    config = (
        SiteConfiguration.objects.first()
        if site_config is _NO_SITE_CONFIG
        else site_config
    )
    return bool(config.allow_towplane_rental) if config else False


class TowplaneRentalChargeForm(forms.ModelForm):
    """One row of the per-renter rental charge table (Issue #968)."""

    class Meta:
        model = TowplaneRentalCharge
        fields = ["member", "hours", "notes"]
        labels = {
            "member": "Member charged",
            "hours": "Hours (non-towing)",
            "notes": "Notes",
        }
        help_texts = {
            "hours": "Hours of non-towing usage charged to this member.",
        }
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        }

    def __init__(self, *args, **kwargs):
        site_config = kwargs.pop("site_config", _NO_SITE_CONFIG)
        member_options = kwargs.pop("member_options", None)
        super().__init__(*args, **kwargs)
        if member_options is not None and not self.is_bound:
            member_queryset = Member.objects.none()
        else:
            member_queryset = get_active_members(site_config=site_config)
        self.fields["member"].queryset = member_queryset
        self.fields["member"].empty_label = "—"
        self.fields["member"].required = False
        self.fields["member"].widget.attrs["class"] = "form-select"
        if member_options is not None:
            self.fields["member"].choices = [
                ("", self.fields["member"].empty_label),
                *member_options,
            ]
        self.fields["hours"].widget.attrs.update(
            {
                "min": "0.0",
                "step": "0.1",
                "class": "form-control",
                "style": "max-width: 8rem",
            }
        )


class _TowplaneRentalChargeFormSetBase(
    modelformset_factory(
        TowplaneRentalCharge,
        form=TowplaneRentalChargeForm,
        extra=0,
        can_delete=True,
    )
):
    """Base formset generated from modelformset_factory."""


class TowplaneRentalChargeFormSet(_TowplaneRentalChargeFormSetBase):
    """Formset for per-renter towplane rental charges.

    ``extra=0`` so no permanent blank row is rendered; rows are added on
    demand via the "Add Renter" button (see edit_closeout_form.html). Blank
    Fully blank rows are still skipped on save so an in-flight extra row never
    fails the non-null ``member`` FK; partially filled rows are invalid.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for form in self.forms:
            form.fields["DELETE"].widget.attrs[
                "class"
            ] = "d-none rental-row-delete-flag"

    def _post_clean(self):
        # Clear the "member" required error on fully blank placeholder rows.
        for form in self.forms:
            if (
                form.is_bound
                and "member" in form._errors
                and not form.cleaned_data.get("member")
                and not form.cleaned_data.get("hours")
            ):
                form._errors.pop("member", None)
        super()._post_clean()

    def clean(self):
        super().clean()
        members = {}
        for form in self.forms:
            if self._should_delete_form(form):
                continue
            form_data = form.cleaned_data
            has_data = any(
                form_data.get(field) not in (None, "")
                for field in ("member", "hours", "notes")
            )
            if has_data and not form_data.get("member"):
                raise forms.ValidationError(
                    "Select a member for each rental charge with entered data."
                )
            member = form_data.get("member")
            if member is not None:
                if member in members:
                    raise forms.ValidationError(
                        "Each member can only have one rental charge per towplane."
                    )
                members[member] = form
        return None


class MaintenanceIssueForm(forms.ModelForm):
    class Meta:
        model = MaintenanceIssue
        fields = ["glider", "towplane", "description", "grounded"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4, "class": "form-control"}),
            "grounded": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "glider": forms.Select(attrs={"class": "form-select"}),
            "towplane": forms.Select(attrs={"class": "form-select"}),
        }

    def clean(self):
        cleaned_data = super().clean() or {}
        glider = cleaned_data.get("glider")
        towplane = cleaned_data.get("towplane")

        if not glider and not towplane:
            raise forms.ValidationError(
                "You must select either a glider or a towplane."
            )

        return cleaned_data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only show club-owned and active gliders
        self.fields["glider"].queryset = Glider.objects.filter(
            club_owned=True, is_active=True
        )

        # Custom towplane sort: club-owned first, then others, with optgroup labels (include inactive and grounded)
        towplanes = Towplane.objects.all()
        club_towplanes = sorted(
            [tp for tp in towplanes if tp.club_owned], key=lambda t: t.name
        )
        other_towplanes = sorted(
            [tp for tp in towplanes if not tp.club_owned], key=lambda t: t.name
        )

        towplane_choices = []
        if club_towplanes:
            towplane_choices.append(
                ("Club towplanes", [(tp.pk, str(tp)) for tp in club_towplanes])
            )
        if other_towplanes:
            towplane_choices.append(
                ("Other", [(tp.pk, str(tp)) for tp in other_towplanes])
            )
        self.fields["towplane"].choices = towplane_choices


# MemberChargeForm
# Issue #615: User-facing form for adding miscellaneous member charges
# (t-shirts, logbooks, aerotow retrieves, etc.) during logsheet management.
# Allows duty officers to create charges without requiring Django admin access.
class MemberChargeForm(forms.ModelForm):
    class Meta:
        model = MemberCharge
        fields = ["member", "chargeable_item", "quantity", "notes"]
        widgets = {
            "member": forms.Select(attrs={"class": "form-select"}),
            "chargeable_item": forms.Select(attrs={"class": "form-select"}),
            "quantity": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "min": "0.01",
                    "step": "0.01",
                }
            ),
            "notes": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 2,
                    "placeholder": "Optional notes about this charge",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Filter member dropdown: active members first, then inactive
        active_statuses = get_active_membership_statuses()
        active_members = Member.objects.filter(
            membership_status__in=active_statuses
        ).order_by("last_name", "first_name")
        inactive_members = Member.objects.exclude(
            membership_status__in=active_statuses
        ).order_by("last_name", "first_name")

        member_choices = [("", "— Select member —")]
        active_member_choices = [
            (m.pk, m.get_full_name() or m.username) for m in active_members  # type: ignore
        ]
        if active_member_choices:
            member_choices.append(
                (
                    "Active Members",
                    active_member_choices,  # type: ignore
                )
            )
        inactive_member_choices = [
            (m.pk, m.get_full_name() or m.username) for m in inactive_members  # type: ignore
        ]
        if inactive_member_choices:
            member_choices.append(
                (
                    "Non-Active Members",
                    inactive_member_choices,  # type: ignore
                )
            )
        self.fields["member"].choices = member_choices

        # Filter chargeable items: only active items, sorted by sort_order
        from siteconfig.models import ChargeableItem

        self.fields["chargeable_item"].queryset = ChargeableItem.objects.filter(
            is_active=True
        ).order_by("sort_order", "name")
        self.fields["chargeable_item"].empty_label = "— Select item —"

        # Make notes optional
        self.fields["notes"].required = False

        # Set default quantity to 1
        if not self.instance.pk:
            self.fields["quantity"].initial = 1

    def clean(self):
        """Validate decimal quantity constraint before save."""
        cleaned_data = super().clean() or {}
        chargeable_item = cleaned_data.get("chargeable_item")
        quantity = cleaned_data.get("quantity")

        if chargeable_item and quantity:
            # Check if decimal quantity is allowed for this item
            if not chargeable_item.allows_decimal_quantity:
                # Check if quantity has decimal places
                if quantity % 1 != 0:
                    self.add_error(
                        "quantity",
                        f"Decimal quantities are not allowed for {chargeable_item.name}. "
                        f"Please enter a whole number.",
                    )

        return cleaned_data


class CommercialTicketIssueForm(forms.Form):
    ride_type = forms.ChoiceField(
        choices=CommercialTicket.RideType.choices,
        initial=CommercialTicket.RideType.STANDARD,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    amount_paid = forms.DecimalField(
        required=False,
        max_digits=8,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
    )
    gift_certificate_number = forms.CharField(
        required=False,
        max_length=100,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    gift_certificate_expires_on = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )
    remarks = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )


class CommercialTicketEditForm(forms.ModelForm):
    class Meta:
        model = CommercialTicket
        fields = [
            "ride_type",
            "amount_paid",
            "gift_certificate_number",
            "gift_certificate_expires_on",
            "remarks",
        ]
        widgets = {
            "ride_type": forms.Select(attrs={"class": "form-select"}),
            "amount_paid": forms.NumberInput(
                attrs={"class": "form-control", "step": "0.01"}
            ),
            "gift_certificate_number": forms.TextInput(attrs={"class": "form-control"}),
            "gift_certificate_expires_on": forms.DateInput(
                attrs={"class": "form-control", "type": "date"}
            ),
            "remarks": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }
