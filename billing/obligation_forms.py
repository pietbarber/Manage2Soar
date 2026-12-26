"""Forms for the Club Obligations pages in ``billing.obligation_views``.

``ClubObligationForm`` creates and edits an obligation.
``ObligationCompletionForm`` collects the details of a completed cycle; it is
a plain form, and the view hands its data to
``billing.obligations.record_completion``.

Member choices are limited to members with an active membership status, plus
the obligation's current responsible member or the ``user`` passed to the
completion form.
"""

from decimal import Decimal
from typing import TypedDict

from django import forms

from billing.ledger_forms import AMOUNT_ERRORS
from billing.models import ClubObligation
from billing.obligations import INTERVAL_CHOICES
from billing.services import member_label
from members.models import Member
from members.utils.membership import get_active_membership_statuses
from siteconfig.timezone_utils import get_club_today


class OptionalAmount(TypedDict):
    """Typed kwargs for an optional money field (shared via ``**`` unpacking)."""

    required: bool
    min_value: Decimal
    max_digits: int
    decimal_places: int
    error_messages: dict[str, str]


OPTIONAL_AMOUNT: OptionalAmount = {
    "required": False,
    "min_value": Decimal("0"),
    "max_digits": 12,
    "decimal_places": 2,
    "error_messages": {**AMOUNT_ERRORS, "min_value": "Enter an amount of $0 or more."},
}


class MemberChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return member_label(obj)


def active_member_choices(include=None):
    members = Member.objects.filter(
        membership_status__in=get_active_membership_statuses()
    )
    if include is not None:
        members = members | Member.objects.filter(pk=include.pk)
    return members.distinct().order_by("last_name", "first_name")


class ClubObligationForm(forms.ModelForm):
    interval_months = forms.TypedChoiceField(
        choices=INTERVAL_CHOICES,
        coerce=int,
        empty_value=None,
        required=False,
        label="Repeats",
    )
    responsible = MemberChoiceField(
        queryset=Member.objects.none(),
        required=False,
        label="Responsible member",
        empty_label="Treasurers",
        help_text="Who gets the reminders. Leave as Treasurers to remind them all.",
    )
    expected_cost = forms.DecimalField(**OPTIONAL_AMOUNT)

    class Meta:
        model = ClubObligation
        fields = (
            "name",
            "agency",
            "next_due_date",
            "interval_months",
            "responsible",
            "reminder_days",
            "expected_cost",
            "link",
            "instructions",
            "is_active",
        )
        labels = {
            "next_due_date": "Next due date",
            "reminder_days": "Remind this many days before",
            "link": "Website",
            "instructions": "How to complete it",
            "is_active": "Active",
        }
        widgets = {
            "next_due_date": forms.DateInput(attrs={"type": "date"}),
            "instructions": forms.Textarea(attrs={"rows": 5}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current = self.instance.responsible if self.instance.pk else None
        self.fields["responsible"].queryset = active_member_choices(include=current)
        self.fields["reminder_days"].widget.attrs["placeholder"] = "60, 30, 7"
        if not self.instance.pk:
            self.fields.pop("is_active")

    def clean_reminder_days(self):
        days = ClubObligation(reminder_days=self.cleaned_data["reminder_days"])
        return ", ".join(str(day) for day in days.reminder_day_list)


class ObligationCompletionForm(forms.Form):
    due_date = forms.DateField(widget=forms.HiddenInput)
    completed_on = forms.DateField(
        initial=get_club_today,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Date completed",
    )
    completed_by = MemberChoiceField(
        queryset=Member.objects.none(), required=False, label="Completed by"
    )
    amount_paid = forms.DecimalField(label="Amount paid", **OPTIONAL_AMOUNT)
    confirmation = forms.CharField(
        max_length=200,
        required=False,
        label="Confirmation number",
        help_text="Receipt, filing, or check number.",
    )
    document_link = forms.URLField(
        required=False,
        label="Link to filed document",
        help_text="For example, a shared Google Drive link to the filed PDF.",
    )
    notes = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, user=None, obligation=None, **kwargs):
        super().__init__(*args, **kwargs)
        if obligation is not None:
            self.fields["due_date"].initial = obligation.next_due_date
        self.fields["completed_by"].queryset = active_member_choices(include=user)
        if user is not None:
            self.fields["completed_by"].initial = user.pk

    def clean_completed_on(self):
        value = self.cleaned_data["completed_on"]
        if value > get_club_today():
            raise forms.ValidationError("The completion date can't be in the future.")
        return value
