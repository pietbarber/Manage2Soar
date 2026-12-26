"""Forms for the duty roster app.

Covers blackouts and duty preferences, day crew edits, instruction requests
and responses, swap requests and offers, glider reservations and the roster
message. Several forms take the acting member (and, for instruction and swap
forms, the assignment, role, date or parent request) as constructor keyword
arguments instead of fields, and set them on the instance in ``save``.

Things to know before editing:

- ``DutyPreferenceForm.clean`` zeroes the percentage of any role the member
  does not hold or that is left out of ``scheduled_roles``, sets a sole
  remaining role to 100, and requires the percentages to total 0 or 99-100. It
  also requires ``suspended_reason`` with ``dont_schedule``. ``pair_with`` and
  ``avoid_with`` are not model fields; ``views.blackout_manage`` stores them
  as ``DutyPairing`` and ``DutyAvoidance`` rows.
- ``InstructionRequestForm.save`` with ``commit=True`` writes through
  ``update_or_create``, so an existing cancelled slot for the same assignment
  and student is reused. On reuse it resets ``created_at`` and calls
  ``duty_roster.signals.send_student_signup_notification`` itself, because the
  ``post_save`` receiver sends that notice only for a newly created row.
- ``GliderReservationForm.clean`` checks the reservation limits from
  ``SiteConfiguration`` under row locks; the reservation views run
  ``is_valid`` and ``save`` inside one ``transaction.atomic`` block. ``save``
  with ``commit=True`` locks the glider row, runs ``full_clean`` and saves.
  On a ``ValidationError`` or ``IntegrityError`` it adds an error to the form
  and returns the instance without saving instead of raising, so callers
  have to check ``form.errors`` afterwards (when editing, ``pk`` is already
  set).
"""

import calendar
from datetime import date

from django import forms
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from tinymce.widgets import TinyMCE

from logsheet.models import Glider, MaintenanceIssue
from members.models import Member
from members.utils.membership import get_active_membership_statuses
from siteconfig.models import ReservationLimitPeriod, SiteConfiguration

from .models import (
    DutyAssignment,
    DutyAssignmentRole,
    DutyPreference,
    DutyRosterMessage,
    DutySwapOffer,
    DutySwapRequest,
    GliderReservation,
    InstructionSlot,
    MemberBlackout,
)
from .utils.role_resolution import RoleResolutionService
from .utils.roles import member_has_role

# Maps member role attributes to their corresponding form field names
DUTY_ROLE_FIELDS = [
    ("instructor", "instructor_percent"),
    ("duty_officer", "duty_officer_percent"),
    ("assistant_duty_officer", "ado_percent"),
    ("towpilot", "towpilot_percent"),
    ("commercial_pilot", "commercial_pilot_percent"),
]


class MemberBlackoutForm(forms.ModelForm):
    class Meta:
        model = MemberBlackout
        fields = ["date", "note"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "note": forms.TextInput(
                attrs={
                    "placeholder": "(Optional) Reason for blackout",
                    "class": "form-control",
                }
            ),
        }

    def __init__(self, *args, member=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.member = member

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.member = self.member
        if commit:
            instance.save()
        return instance


class DutyPreferenceForm(forms.ModelForm):
    pair_with = forms.ModelMultipleChoiceField(
        queryset=Member.objects.none(),
        required=False,
        widget=forms.SelectMultiple(
            attrs={"class": "form-select multi-select-responsive"}
        ),
    )
    avoid_with = forms.ModelMultipleChoiceField(
        queryset=Member.objects.none(),
        required=False,
        widget=forms.SelectMultiple(
            attrs={"class": "form-select multi-select-responsive"}
        ),
    )

    max_assignments_per_month = forms.DecimalField(
        min_value=0,
        max_value=12,
        decimal_places=2,
        label="Monthly assignment rate (assignments per month)",
        initial=DutyPreference._meta.get_field("max_assignments_per_month").default,
        widget=forms.NumberInput(
            attrs={"class": "form-control", "step": "0.01", "min": "0", "max": "12"}
        ),
    )

    class Meta:
        model = DutyPreference
        fields = [
            "dont_schedule",
            "scheduling_suspended",
            "suspended_reason",
            "preferred_day",
            "comment",
            "instructor_percent",
            "duty_officer_percent",
            "ado_percent",
            "towpilot_percent",
            "commercial_pilot_percent",
            "max_assignments_per_month",
            "allow_weekend_double",
        ]
        widgets = {
            "suspended_reason": forms.TextInput(attrs={"placeholder": "Optional"}),
        }

    @staticmethod
    def _member_has_role(member, role_attr):
        return member_has_role(member, role_attr)

    def _is_role_scheduled(self, role_attr):
        if self.scheduled_roles is None:
            return True
        return role_attr in self.scheduled_roles

    def _should_accept_role_percent(self, member, role_attr):
        return (
            bool(member)
            and self._is_role_scheduled(role_attr)
            and self._member_has_role(member, role_attr)
        )

    def _count_member_roles(self, member):
        """Count how many duty roles the member has."""
        if not member:
            return 0
        return sum(
            self._member_has_role(member, role_attr)
            and self._is_role_scheduled(role_attr)
            for role_attr, _ in DUTY_ROLE_FIELDS
        )

    def _get_single_role_field(self, member):
        """Get the percentage field name for a member's single role, or None if multiple/no roles."""
        if not member or self._count_member_roles(member) != 1:
            return None

        for role_attr, field_name in DUTY_ROLE_FIELDS:
            if self._member_has_role(member, role_attr) and self._is_role_scheduled(
                role_attr
            ):
                return field_name

        return None

    def __init__(self, *args, member=None, scheduled_roles=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.member = member
        self.scheduled_roles = (
            set(scheduled_roles) if scheduled_roles is not None else None
        )

        if member:
            selectable_members = (
                Member.objects.filter(is_active=True)
                .exclude(id=member.id)
                .order_by("last_name", "first_name")
            )
            self.fields["pair_with"].queryset = selectable_members
            self.fields["avoid_with"].queryset = selectable_members

        # Make percentage fields not required if user doesn't have those roles
        # and set appropriate defaults
        if member:
            # Count how many roles the member has
            role_count = self._count_member_roles(member)

            # If member has only one role, default it to 100%
            for role_attr, field_name in DUTY_ROLE_FIELDS:
                has_role = self._member_has_role(member, role_attr)
                is_scheduled = self._is_role_scheduled(role_attr)
                if not has_role or not is_scheduled:
                    self.fields[field_name].required = False
                    self.fields[field_name].initial = 0
                elif role_count == 1:
                    # Only this role, set to 100% and make not required since we'll auto-set it
                    self.fields[field_name].required = False
                    self.fields[field_name].initial = 100

    def clean(self):
        cleaned_data = super().clean()

        member = self.member
        for role_attr, field_name in DUTY_ROLE_FIELDS:
            if not self._should_accept_role_percent(member, role_attr):
                cleaned_data[field_name] = 0

        # Handle single-role members automatically
        single_role_field = (
            self._get_single_role_field(self.member) if self.member else None
        )
        if self.member and single_role_field:
            cleaned_data[single_role_field] = 100

        # Validate that dont_schedule requires a reason
        suspended_reason = cleaned_data.get("suspended_reason") or ""
        if cleaned_data.get("dont_schedule") and not suspended_reason.strip():
            raise forms.ValidationError(
                {
                    "suspended_reason": "A reason is required when requesting not to be scheduled."
                }
            )

        total = (
            (cleaned_data.get("instructor_percent") or 0)
            + (cleaned_data.get("duty_officer_percent") or 0)
            + (cleaned_data.get("ado_percent") or 0)
            + (cleaned_data.get("towpilot_percent") or 0)
            + (cleaned_data.get("commercial_pilot_percent") or 0)
        )
        # Accept 99-100% to handle rounding (e.g., 33% + 66% = 99%)
        if total != 0 and not (99 <= total <= 100):
            raise forms.ValidationError(
                "Your total duty percentages must add up to 99-100% (to accommodate rounding) or be all 0."
            )
        return cleaned_data


# duty_roster/forms.py


class DutyAssignmentForm(forms.ModelForm):
    class Meta:
        model = DutyAssignment
        fields = [
            "instructor",
            "surge_instructor",
            "tow_pilot",
            "surge_tow_pilot",
            "commercial_pilot",
            "duty_officer",
            "assistant_duty_officer",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Optional: Limit dropdowns to members with the right roles
        active_statuses = get_active_membership_statuses()
        active_members = Member.objects.filter(membership_status__in=active_statuses)
        self.fields["instructor"].queryset = active_members.filter(
            instructor=True
        ).order_by("last_name", "first_name")
        self.fields["surge_instructor"].queryset = active_members.filter(
            instructor=True
        ).order_by("last_name", "first_name")
        self.fields["tow_pilot"].queryset = active_members.filter(
            towpilot=True
        ).order_by("last_name", "first_name")
        self.fields["surge_tow_pilot"].queryset = active_members.filter(
            towpilot=True
        ).order_by("last_name", "first_name")
        self.fields["commercial_pilot"].queryset = active_members.filter(
            glider_rating="commercial"
        ).order_by("last_name", "first_name")
        self.fields["duty_officer"].queryset = active_members.filter(
            duty_officer=True
        ).order_by("last_name", "first_name")
        self.fields["assistant_duty_officer"].queryset = active_members.filter(
            assistant_duty_officer=True
        ).order_by("last_name", "first_name")

        # Apply Bootstrap 5 styling to all select widgets (issue #614).
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-select")


class InstructionRequestForm(forms.ModelForm):
    """Form for students to request instruction on a duty day."""

    # Custom field for instruction types as checkboxes
    instruction_types = forms.MultipleChoiceField(
        choices=InstructionSlot.INSTRUCTION_TYPE_CHOICES,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
        required=False,
        help_text="Select the type(s) of instruction you're requesting",
    )

    student_notes = forms.CharField(
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 3,
                "placeholder": "Tell the instructor what you'd like to work on...",
            }
        ),
        required=False,
        help_text="Additional details about your instruction request",
    )

    class Meta:
        model = InstructionSlot
        fields = ["instruction_types", "student_notes"]

    def __init__(self, *args, assignment=None, student=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.assignment = assignment
        self.student = student

    def clean(self):
        cleaned_data = super().clean()

        if not self.assignment:
            raise forms.ValidationError("No duty assignment specified.")

        if not self.student:
            raise forms.ValidationError("No student specified.")

        # Check if student already has a request for this day
        existing = (
            InstructionSlot.objects.filter(
                assignment=self.assignment,
                student=self.student,
            )
            .exclude(status="cancelled")
            .exists()
        )

        if existing:
            raise forms.ValidationError(
                "You have already requested instruction for this day."
            )

        # Check if there's an instructor assigned
        if not self.assignment.instructor and not self.assignment.surge_instructor:
            raise forms.ValidationError(
                "No instructor is scheduled for this day. "
                "Please check back later or choose another day."
            )

        # Capacity check: block new sign-ups when all available slots are taken.
        # Read config directly to avoid a circular import with views.py.
        # Use .first() to avoid MultipleObjectsReturned on misconfigured DBs.
        config = SiteConfiguration.objects.order_by("pk").first()
        instruction_surge_threshold = (
            config.instruction_surge_threshold if config is not None else 4
        )
        max_students_per_instructor = (
            getattr(
                config,
                "instruction_max_students_per_instructor",
                instruction_surge_threshold,
            )
            if config is not None
            else 4
        )

        current_accepted = (
            InstructionSlot.objects.filter(
                assignment=self.assignment,
                instructor_response="accepted",
            )
            .exclude(status="cancelled")
            .count()
        )

        # With both instructors assigned, total capacity doubles.
        has_surge = bool(
            self.assignment.instructor and self.assignment.surge_instructor
        )
        total_capacity = (
            max_students_per_instructor * 2
            if has_surge
            else max_students_per_instructor
        )
        if current_accepted >= total_capacity:
            raise forms.ValidationError(
                "Instruction is fully booked for this day. "
                "Please check back later or choose another date."
            )

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        assert self.assignment is not None  # Validated in clean()
        instance.assignment = self.assignment
        instance.student = self.student
        # When both instructors are present the slot is left unassigned (None) so
        # either instructor can accept it into their own queue (Issue #665).
        # With only one instructor, assign directly to that instructor.
        if self.assignment.instructor and self.assignment.surge_instructor:
            instance.instructor = None
        else:
            instance.instructor = (
                self.assignment.instructor or self.assignment.surge_instructor
            )
        instance.status = "pending"
        instance.instructor_response = "pending"
        if commit:
            requested_at = timezone.now()
            # Reuse an existing cancelled slot for this (assignment, student)
            # instead of inserting a duplicate row that violates the unique
            # database constraint.
            instance, created = InstructionSlot.objects.update_or_create(
                assignment=self.assignment,
                student=self.student,
                defaults={
                    "instructor": instance.instructor,
                    "instruction_types": instance.instruction_types,
                    "student_notes": instance.student_notes,
                    "status": instance.status,
                    "instructor_response": instance.instructor_response,
                    "instructor_note": "",
                    "instructor_response_at": None,
                },
            )
            if not created:
                # Preserve request ordering semantics by treating re-requests
                # as new requests in instructor queues.
                InstructionSlot.objects.filter(pk=instance.pk).update(
                    created_at=requested_at
                )
                instance.created_at = requested_at
                # update_or_create triggers post_save(created=False), which does
                # not send the new-signup notification in the signal handler.
                # Re-requests should notify instructors just like new requests.
                from .signals import send_student_signup_notification

                send_student_signup_notification(instance)
            self.instance = instance
        return instance


class InstructorResponseForm(forms.ModelForm):
    """Form for instructors to accept or reject student requests."""

    class Meta:
        model = InstructionSlot
        fields = ["instructor_note"]
        widgets = {
            "instructor_note": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Optional note to student (e.g., scheduling instructions, reasons for declining)",
                }
            ),
        }

    def __init__(self, *args, instructor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instructor = instructor

    def accept(self):
        """Accept the instruction request."""
        if self.instance and self.instructor:
            note = self.cleaned_data.get("instructor_note", "")
            self.instance.accept(instructor=self.instructor, note=note)
            return self.instance
        return None

    def reject(self):
        """Reject the instruction request."""
        if self.instance:
            note = self.cleaned_data.get("instructor_note", "")
            self.instance.reject(note=note)
            return self.instance
        return None


class DutySwapRequestForm(forms.ModelForm):
    """Form for creating a swap/coverage request."""

    class Meta:
        model = DutySwapRequest
        fields = ["request_type", "direct_request_to", "notes", "is_emergency"]
        widgets = {
            "request_type": forms.RadioSelect(
                attrs={"class": "form-check-input"},
            ),
            "notes": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Reason for needing coverage (e.g., 'Bar mitzvah', 'Out of town')",
                }
            ),
            "is_emergency": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "request_type": "Who should receive this request?",
            "direct_request_to": "Specific member",
            "notes": "Reason (optional but helpful)",
            "is_emergency": "This is urgent (less than 48 hours notice)",
        }

    def __init__(
        self,
        *args,
        role=None,
        date=None,
        requester=None,
        dynamic_role_key="",
        dynamic_role_label="",
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.role = role
        self.date = date
        self.requester = requester
        self.dynamic_role_key = dynamic_role_key or ""
        self.dynamic_role_label = dynamic_role_label or ""

        # Ensure labels are set (sometimes Meta labels don't apply correctly)
        self.fields["request_type"].label = "Who should receive this request?"
        self.fields["request_type"].choices = [
            ("general", "Broadcast to all eligible members"),
            ("direct", "Request specific member"),
        ]
        self.fields["direct_request_to"].label = "Specific member"
        self.fields["notes"].label = "Reason (optional but helpful)"
        self.fields["is_emergency"].label = "This is urgent (less than 48 hours notice)"

        # Filter direct_request_to to only show eligible members for this role
        if role:
            role_attr_map = {
                "DO": "duty_officer",
                "ADO": "assistant_duty_officer",
                "INSTRUCTOR": "instructor",
                "TOW": "towpilot",
            }
            role_attr = role_attr_map.get(role)

            if role_attr:
                active_statuses = get_active_membership_statuses()
                eligible = Member.objects.filter(
                    **{role_attr: True},
                    membership_status__in=active_statuses,
                ).exclude(pk=requester.pk if requester else None)
                self.fields["direct_request_to"].queryset = eligible
            elif role == "DYNAMIC" and self.dynamic_role_key:
                active_statuses = get_active_membership_statuses()
                candidates = Member.objects.filter(
                    membership_status__in=active_statuses
                ).exclude(pk=requester.pk if requester else None)
                role_service = RoleResolutionService(
                    site_configuration=SiteConfiguration.objects.first()
                )
                eligible_ids = role_service.get_eligible_member_ids(
                    self.dynamic_role_key,
                    members_queryset=candidates,
                )
                self.fields["direct_request_to"].queryset = Member.objects.filter(
                    id__in=eligible_ids
                ).order_by("last_name", "first_name")
            else:
                self.fields["direct_request_to"].queryset = Member.objects.none()

        self.fields["direct_request_to"].required = False
        self.fields["direct_request_to"].widget.attrs["class"] = "form-select"

    def clean(self):
        cleaned_data = super().clean()
        request_type = cleaned_data.get("request_type")
        direct_to = cleaned_data.get("direct_request_to")

        if request_type == "direct" and not direct_to:
            self.add_error(
                "direct_request_to",
                "Please select a specific member for a direct request.",
            )

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.role = self.role
        instance.original_date = self.date
        instance.requester = self.requester
        instance.dynamic_role_key = self.dynamic_role_key
        instance.dynamic_role_label = self.dynamic_role_label

        # If not direct, clear the direct_request_to field
        if instance.request_type != "direct":
            instance.direct_request_to = None

        if commit:
            instance.save()
        return instance


class DutySwapOfferForm(forms.ModelForm):
    """Form for making an offer to help with a swap request."""

    proposed_swap_date = forms.TypedChoiceField(
        required=False,
        coerce=lambda v: date.fromisoformat(v) if v else None,
        empty_value=None,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    class Meta:
        model = DutySwapOffer
        fields = ["offer_type", "proposed_swap_date", "notes"]
        widgets = {
            "offer_type": forms.RadioSelect(attrs={"class": "form-check-input"}),
            "notes": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 2,
                    "placeholder": "Optional note (e.g., 'I can only do morning shift')",
                }
            ),
        }
        labels = {
            "offer_type": "How would you like to help?",
            "proposed_swap_date": "If swapping, which date should they take?",
            "notes": "Note (optional)",
        }

    def __init__(self, *args, swap_request=None, offered_by=None, **kwargs):
        incoming_data = kwargs.get("data")
        data_from_args = False
        if incoming_data is None and args:
            possible_data = args[0]
            if hasattr(possible_data, "get"):
                incoming_data = possible_data
                data_from_args = True

        if incoming_data is not None and incoming_data.get("offer_type") != "swap":
            mutable_data = incoming_data.copy()
            mutable_data["proposed_swap_date"] = ""
            if data_from_args:
                args = (mutable_data, *args[1:])
            else:
                kwargs["data"] = mutable_data

        super().__init__(*args, **kwargs)
        self.swap_request = swap_request
        self.offered_by = offered_by
        self.fields["proposed_swap_date"].required = False
        self._available_swap_dates = self._get_available_swap_dates()

        if self._available_swap_dates:
            date_choices = [("", "Select one of your scheduled duty dates")] + [
                (d.isoformat(), d.strftime("%a, %b %d, %Y"))
                for d in self._available_swap_dates
            ]
        else:
            date_choices = [("", "No eligible upcoming duty dates found")]

        self.fields["proposed_swap_date"].choices = date_choices

        # Set choices on the field, not the widget
        # Make the swap option dynamic based on the request date
        swap_date_str = (
            swap_request.original_date.strftime("%b %d")
            if swap_request
            else "their date"
        )
        if self._available_swap_dates:
            self.fields["offer_type"].choices = [
                ("cover", "Cover - I'll take this duty (no swap needed)"),
                ("swap", f"Swap - I'll take {swap_date_str} if they take my date"),
            ]
            self.fields["offer_type"].help_text = (
                "Swap offers are available because you have eligible upcoming duty dates."
            )
        else:
            self.fields["offer_type"].choices = [
                ("cover", "Cover - I'll take this duty (no swap needed)"),
            ]
            self.fields["offer_type"].help_text = (
                "No eligible upcoming duty dates were found for you, so only cover offers are available."
            )

    def _get_available_swap_dates(self):
        """Return sorted upcoming duty dates where the offerer holds this same role."""
        if not self.swap_request or not self.offered_by:
            return []

        today = timezone.localdate()
        role = self.swap_request.role

        if role == "DYNAMIC":
            if not self.swap_request.dynamic_role_key:
                return []

            dates = (
                DutyAssignmentRole.objects.filter(
                    member=self.offered_by,
                    role_key=self.swap_request.dynamic_role_key,
                    assignment__date__gte=today,
                    assignment__is_scheduled=True,
                )
                .values_list("assignment__date", flat=True)
                .distinct()
                .order_by("assignment__date")
            )
            return list(dates)

        role_field_map = {
            "DO": "duty_officer",
            "ADO": "assistant_duty_officer",
            "INSTRUCTOR": "instructor",
            "TOW": "tow_pilot",
        }
        role_field = role_field_map.get(role)
        if not role_field:
            return []

        dates = (
            DutyAssignment.objects.filter(
                date__gte=today,
                is_scheduled=True,
                **{role_field: self.offered_by},
            )
            .values_list("date", flat=True)
            .order_by("date")
        )
        return list(dates)

    def clean(self):
        from django.utils import timezone

        cleaned_data = super().clean()
        offer_type = cleaned_data.get("offer_type")
        proposed_date = cleaned_data.get("proposed_swap_date")

        if offer_type == "swap" and not proposed_date:
            if not self._available_swap_dates:
                self.add_error(
                    "proposed_swap_date",
                    "You do not have any upcoming duty dates eligible for this swap.",
                )
                return cleaned_data
            self.add_error(
                "proposed_swap_date",
                "Please select a date for the swap.",
            )

        if proposed_date and proposed_date not in set(self._available_swap_dates):
            self.add_error(
                "proposed_swap_date",
                "Please choose one of your eligible scheduled duty dates.",
            )
            return cleaned_data

        if proposed_date:
            today = timezone.localdate()
            if proposed_date < today:
                self.add_error(
                    "proposed_swap_date",
                    "Swap date must be in the future.",
                )

        if (
            offer_type == "swap"
            and proposed_date
            and self.swap_request
            and self.offered_by
            and self.swap_request.role == "DYNAMIC"
        ):
            dynamic_role_key = self.swap_request.dynamic_role_key
            if not dynamic_role_key:
                self.add_error(
                    "proposed_swap_date",
                    "This dynamic swap request is missing role metadata.",
                )
            else:
                has_assignment = DutyAssignmentRole.objects.filter(
                    assignment__date=proposed_date,
                    role_key=dynamic_role_key,
                    member=self.offered_by,
                ).exists()
                if not has_assignment:
                    self.add_error(
                        "proposed_swap_date",
                        "You can only swap with a date where you hold this same dynamic role.",
                    )

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.swap_request = self.swap_request
        instance.offered_by = self.offered_by

        # Clear proposed_swap_date if not a swap
        if instance.offer_type != "swap":
            instance.proposed_swap_date = None

        if commit:
            instance.save()
        return instance


class GliderReservationForm(forms.ModelForm):
    """Form for members to create glider reservations."""

    class Meta:
        model = GliderReservation
        fields = [
            "glider",
            "date",
            "reservation_type",
            "time_preference",
            "start_time",
            "end_time",
            "purpose",
        ]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "start_time": forms.TimeInput(
                attrs={"type": "time", "class": "form-control"}
            ),
            "end_time": forms.TimeInput(
                attrs={"type": "time", "class": "form-control"}
            ),
            "reservation_type": forms.Select(attrs={"class": "form-select"}),
            "time_preference": forms.Select(attrs={"class": "form-select"}),
            "glider": forms.Select(attrs={"class": "form-select"}),
            "purpose": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Optional: Additional details about your planned flight (badge attempt, guest info, etc.)",
                }
            ),
        }

    def __init__(self, *args, member=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.member = member

        # Filter gliders to only show club-owned, active, non-grounded gliders
        config = SiteConfiguration.objects.first()

        # Efficiently filter out grounded gliders using a database query
        # rather than loading all gliders and checking the is_grounded property
        grounded_subquery = MaintenanceIssue.objects.filter(
            glider=OuterRef("pk"), grounded=True, resolved=False
        )

        available_gliders = (
            Glider.objects.filter(
                is_active=True,
                club_owned=True,
            )
            .exclude(Exists(grounded_subquery))
            .order_by("competition_number")
        )

        # If two-seater reservations are not allowed, filter them out
        if config and not config.allow_two_seater_reservations:
            available_gliders = available_gliders.filter(seats=1)

        self.fields["glider"].queryset = available_gliders

        # Make start_time and end_time not required (they're only for specific time preference)
        self.fields["start_time"].required = False
        self.fields["end_time"].required = False
        self.fields["purpose"].required = False

        # Add helpful labels
        self.fields["reservation_type"].help_text = (
            "Select the type of flight you're planning."
        )
        self.fields["time_preference"].help_text = (
            "Choose when you'd like to fly. Select 'Specific Time' for exact times."
        )

    def clean(self):
        from django.db import transaction
        from django.utils import timezone

        cleaned_data = super().clean()
        time_preference = cleaned_data.get("time_preference")
        start_time = cleaned_data.get("start_time")
        end_time = cleaned_data.get("end_time")
        date = cleaned_data.get("date")

        # Validate time requirement for specific time preference
        if time_preference == "specific" and not start_time:
            self.add_error(
                "start_time",
                "Start time is required when using specific time preference.",
            )

        # Validate end_time is after start_time if both provided
        if start_time and end_time and end_time <= start_time:
            self.add_error(
                "end_time",
                "End time must be after start time.",
            )

        # Validate date is in the future (or today)
        if date:
            today = timezone.now().date()
            if date < today:
                self.add_error(
                    "date", "Reservation date must be today or in the future."
                )

        # Check reservation limits (use transaction to prevent race conditions)
        if self.member and date:
            with transaction.atomic():
                # Lock a deterministic row to serialize reservation-cap checks for
                # this member and avoid phantom inserts bypassing count limits.
                Member.objects.select_for_update().filter(pk=self.member.pk).exists()

                config = SiteConfiguration.objects.first()
                reservation_limit = getattr(config, "max_reservations_per_year", 3)
                reservation_limit_period = getattr(
                    config,
                    "reservation_limit_period",
                    ReservationLimitPeriod.YEARLY,
                )

                # Lock the member's reservations for the active policy period.
                reservations_qs = GliderReservation.objects.filter(
                    member=self.member,
                    status__in=["confirmed", "completed"],
                )
                if reservation_limit_period == ReservationLimitPeriod.QUARTERLY:
                    quarter = ((date.month - 1) // 3) + 1
                    start_month = ((quarter - 1) * 3) + 1
                    end_month = start_month + 2
                    reservations_qs = reservations_qs.filter(
                        date__year=date.year,
                        date__month__gte=start_month,
                        date__month__lte=end_month,
                    )
                else:
                    reservations_qs = reservations_qs.filter(date__year=date.year)

                reservations_qs = reservations_qs.select_for_update()

                # Exclude the current instance if editing (not creating)
                if self.instance and self.instance.pk:
                    reservations_qs = reservations_qs.exclude(pk=self.instance.pk)

                current_count = reservations_qs.count()
                # Skip limit check if reservation_limit is 0 (unlimited)
                if reservation_limit > 0 and current_count >= reservation_limit:
                    if reservation_limit_period == ReservationLimitPeriod.QUARTERLY:
                        self.add_error(
                            None,
                            f"You have reached the maximum of {reservation_limit} reservations for Q{quarter} {date.year}.",
                        )
                    else:
                        self.add_error(
                            None,
                            f"You have reached the maximum of {reservation_limit} reservations for {date.year}.",
                        )

                # Check for monthly reservation limits
                monthly_limit = config.max_reservations_per_month if config else 0
                if monthly_limit > 0:
                    monthly_reservations = GliderReservation.objects.filter(
                        member=self.member,
                        date__year=date.year,
                        date__month=date.month,
                        status__in=["confirmed", "completed"],
                    ).select_for_update()

                    # Exclude the current instance if editing
                    if self.instance and self.instance.pk:
                        monthly_reservations = monthly_reservations.exclude(
                            pk=self.instance.pk
                        )

                    monthly_count = monthly_reservations.count()
                    if monthly_count >= monthly_limit:
                        month_name = calendar.month_name[date.month]
                        self.add_error(
                            None,
                            f"You have reached the maximum of {monthly_limit} reservations for {month_name} {date.year}.",
                        )

        return cleaned_data

    def clean_glider(self):
        """Additional validation for the glider field."""
        glider = self.cleaned_data.get("glider")
        if not glider:
            return glider

        # Check two-seater reservation permission
        config = SiteConfiguration.objects.first()
        if glider.seats >= 2 and config and not config.allow_two_seater_reservations:
            raise forms.ValidationError(
                "Two-seater glider reservations are not currently allowed."
            )

        return glider

    def save(self, commit=True):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db import IntegrityError, transaction

        instance = super().save(commit=False)
        instance.member = self.member

        if commit:
            try:
                # Serialize every reservation write for selected aircraft. This
                # closes full-day-versus-partial-slot races that cannot be covered
                # by unique_active_reservation_per_slot alone.
                with transaction.atomic():
                    Glider.objects.select_for_update().get(pk=instance.glider_id)
                    instance.full_clean()
                    instance.save()
            except DjangoValidationError as e:
                # Re-add validation errors to the form for proper display
                if hasattr(e, "error_dict") and e.error_dict:
                    for field, errors in e.error_dict.items():
                        for error in errors:
                            if field == "__all__":
                                self.add_error(None, error)
                            else:
                                self.add_error(field, error)
                else:
                    self.add_error(None, str(e))
                # Don't save, return unsaved instance
                return instance
            except IntegrityError:
                # Handle race condition where another reservation was created
                self.add_error(
                    None,
                    "This glider is no longer available for the selected time. Please try again.",
                )
                return instance

        return instance


class GliderReservationCancelForm(forms.Form):
    """Form for cancelling a glider reservation."""

    cancellation_reason = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 2,
                "placeholder": "Optional: Reason for cancellation",
            }
        ),
        label="Reason for cancellation",
    )


class DutyRosterMessageForm(forms.ModelForm):
    """Form for editing the Rostermeister's announcement message (Issue #551)."""

    class Meta:
        model = DutyRosterMessage
        fields = ["content", "is_active"]
        widgets = {
            "content": TinyMCE(
                attrs={
                    "class": "form-control",
                    "rows": 10,
                }
            ),
            "is_active": forms.CheckboxInput(
                attrs={
                    "class": "form-check-input",
                }
            ),
        }
        labels = {
            "content": "Announcement Message",
            "is_active": "Display this message on the duty calendar",
        }
        help_texts = {
            "content": "Use the editor to format your message. This will be displayed "
            "at the top of the duty calendar for all members to see.",
            "is_active": "Uncheck to hide the message without deleting the content.",
        }
