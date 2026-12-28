"""Forms for the club books pages in ``billing.ledger_views``.

They cover expenses, income, cash transfers, general journal entries, the
chart of accounts, Finances Setup, journal reversals and the ledger filter.
Apart from ``AccountForm``, which is a model form, they only validate input;
the views pass the cleaned data to ``billing.ledger_services`` for posting,
or, for the ledger filter, use it to narrow the list.

Two helpers are shared with other form modules: ``grouped_account_choices``
is used by ``billing.forms`` and ``AMOUNT_ERRORS`` by
``billing.obligation_forms``.
"""

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from billing.ledger_services import (
    bank_accounts,
    member_balance_after_reimbursement,
)
from billing.models import Account, JournalEntry
from billing.services import member_label
from members.models import Member
from members.utils.membership import get_active_membership_statuses
from siteconfig.timezone_utils import get_club_today

# Plain-English versions of Django's digit-count messages, for any amount field.
AMOUNT_ERRORS = {
    "max_digits": "Amounts can be at most $9,999,999,999.99.",
    "max_whole_digits": "Amounts can be at most $9,999,999,999.99.",
    "max_decimal_places": "Use dollars and cents, with at most 2 decimal places.",
}
AMOUNT_FIELD = dict(
    min_value=Decimal("0.01"),
    max_digits=12,
    decimal_places=2,
    error_messages={**AMOUNT_ERRORS, "min_value": "Enter an amount of at least $0.01."},
)


def _date_field(**kwargs):
    return forms.DateField(
        initial=get_club_today, widget=forms.DateInput(attrs={"type": "date"}), **kwargs
    )


def cash_accounts():
    return Account.objects.filter(is_active=True, is_cash=True)


def postable_accounts():
    """Accounts a treasurer may post to directly (never Member Receivables)."""
    return Account.objects.filter(is_active=True).exclude(
        system_role=Account.Role.MEMBER_RECEIVABLES
    )


ACCOUNT_GROUP_LABELS = {
    Account.Type.ASSET: "Assets (Debit increases)",
    Account.Type.LIABILITY: "Liabilities (Credit increases)",
    Account.Type.EQUITY: "Equity (Credit increases)",
    Account.Type.INCOME: "Income (Credit increases)",
    Account.Type.EXPENSE: "Expenses (Debit increases)",
}


def grouped_account_choices(queryset, empty_label="---------"):
    """Select choices with one option group per account type, in chart order."""
    accounts = list(queryset.order_by("code"))
    choices = [("", empty_label)]
    for account_type, label in ACCOUNT_GROUP_LABELS.items():
        group = [
            (account.pk, str(account))
            for account in accounts
            if account.type == account_type
        ]
        if group:
            choices.append((label, group))
    return choices


class _EntryDetailsForm(forms.Form):
    """Fields shared by every club-books entry form."""

    date = _date_field()
    memo = forms.CharField(max_length=255, label="Description")
    reference = forms.CharField(
        max_length=100,
        required=False,
        help_text="Check number, invoice, or confirmation number.",
    )
    internal_note = forms.CharField(
        required=False,
        label="Internal note",
        widget=forms.Textarea(attrs={"rows": 2}),
    )


class ExpenseForm(_EntryDetailsForm):
    paid_from = forms.ModelChoiceField(queryset=Account.objects.none())
    expense_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), label="Category"
    )
    amount = forms.DecimalField(**AMOUNT_FIELD)
    payee = forms.CharField(max_length=150, required=False, label="Paid to")

    field_order = (
        "date",
        "payee",
        "expense_account",
        "amount",
        "paid_from",
        "memo",
        "reference",
        "internal_note",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["paid_from"].queryset = cash_accounts()
        self.fields["expense_account"].queryset = Account.objects.filter(
            is_active=True, type=Account.Type.EXPENSE
        )


class MemberPaidExpenseForm(_EntryDetailsForm):
    member = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        label="Paid by member",
        help_text="Their member account is credited for this amount.",
    )
    expense_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), label="Category"
    )
    amount = forms.DecimalField(**AMOUNT_FIELD)

    field_order = (
        "date",
        "member",
        "expense_account",
        "amount",
        "memo",
        "reference",
        "internal_note",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["memo"].help_text = "Shown on the member's statement."
        self.fields["member"].queryset = Member.objects.filter(
            membership_status__in=get_active_membership_statuses()
        ).order_by("last_name", "first_name")
        self.fields["expense_account"].queryset = Account.objects.filter(
            is_active=True, type=Account.Type.EXPENSE
        )


class MemberReimbursementForm(_EntryDetailsForm):
    """Cash the club pays a member out of their account balance.

    Paying out more than the member's credit is allowed, but only after the
    treasurer ticks ``confirm_overdraw``. The box stays hidden until the
    first submit that would leave the member owing the club.
    """

    member = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        label="Paid to member",
        help_text="Their member account is debited for this amount.",
    )
    amount = forms.DecimalField(**AMOUNT_FIELD)
    paid_from = forms.ModelChoiceField(queryset=Account.objects.none())
    confirm_overdraw = forms.BooleanField(
        required=False,
        widget=forms.HiddenInput,
        label="Post it anyway; the member will owe the club",
    )

    field_order = (
        "date",
        "member",
        "amount",
        "paid_from",
        "memo",
        "reference",
        "internal_note",
        "confirm_overdraw",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["memo"].help_text = "Shown on the member's statement."
        self.fields["member"].queryset = Member.objects.filter(
            membership_status__in=get_active_membership_statuses()
        ).order_by("last_name", "first_name")
        self.fields["paid_from"].queryset = cash_accounts()

    def clean(self):
        cleaned = super().clean()
        member, amount = cleaned.get("member"), cleaned.get("amount")
        if member is None or amount is None:
            return cleaned
        after = member_balance_after_reimbursement(member, amount)
        if after > 0 and not cleaned.get("confirm_overdraw"):
            self.fields["confirm_overdraw"].widget = forms.CheckboxInput()
            before = after - amount
            now = (
                f"${-before:,.2f} in credit"
                if before < 0
                else (
                    f"${before:,.2f} owed to the club"
                    if before > 0
                    else "a zero balance"
                )
            )
            self.add_error(
                None,
                f"{member_label(member)} has {now}. Paying ${amount:,.2f} "
                f"leaves them owing the club ${after:,.2f}. Tick the box below "
                "to post it anyway.",
            )
        return cleaned


class IncomeForm(_EntryDetailsForm):
    deposit_to = forms.ModelChoiceField(queryset=Account.objects.none())
    income_account = forms.ModelChoiceField(
        queryset=Account.objects.none(), label="Category"
    )
    amount = forms.DecimalField(**AMOUNT_FIELD)
    payee = forms.CharField(max_length=150, required=False, label="Received from")

    field_order = (
        "date",
        "payee",
        "income_account",
        "amount",
        "deposit_to",
        "memo",
        "reference",
        "internal_note",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["deposit_to"].queryset = cash_accounts()
        self.fields["income_account"].queryset = Account.objects.filter(
            is_active=True, type=Account.Type.INCOME
        )


class TransferForm(_EntryDetailsForm):
    from_account = forms.ModelChoiceField(queryset=Account.objects.none(), label="From")
    to_account = forms.ModelChoiceField(queryset=Account.objects.none(), label="To")
    amount = forms.DecimalField(**AMOUNT_FIELD)

    field_order = (
        "date",
        "from_account",
        "to_account",
        "amount",
        "memo",
        "reference",
        "internal_note",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["from_account"].queryset = cash_accounts()
        self.fields["to_account"].queryset = cash_accounts()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("from_account") and cleaned.get("from_account") == cleaned.get(
            "to_account"
        ):
            raise ValidationError("Choose two different accounts.")
        return cleaned


class JournalHeaderForm(_EntryDetailsForm):
    payee = forms.CharField(max_length=150, required=False)

    field_order = ("date", "memo", "payee", "reference", "internal_note")


class JournalLineForm(forms.Form):
    account = forms.ModelChoiceField(
        queryset=Account.objects.none(),
        required=False,
        error_messages={
            "invalid_choice": "That account is no longer available. Choose another."
        },
    )
    debit = forms.DecimalField(required=False, **AMOUNT_FIELD)
    credit = forms.DecimalField(required=False, **AMOUNT_FIELD)
    memo = forms.CharField(max_length=255, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field = self.fields["account"]
        field.queryset = postable_accounts()
        # Validation still uses the queryset; the groups only change the display.
        field.choices = grouped_account_choices(field.queryset)

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            # A field already explains the problem; the checks below would
            # misread the rejected value as blank.
            return cleaned
        account = cleaned.get("account")
        debit, credit = cleaned.get("debit"), cleaned.get("credit")
        if not account and not debit and not credit:
            return cleaned
        if not account:
            raise ValidationError("Choose an account for this line.")
        if bool(debit) == bool(credit):
            raise ValidationError("Enter a debit or a credit, not both.")
        return cleaned


class BaseJournalLineFormSet(forms.BaseFormSet):
    def filled_lines(self):
        return [
            form.cleaned_data
            for form in self.forms
            if form.cleaned_data and form.cleaned_data.get("account")
        ]

    def clean(self):
        super().clean()
        if any(self.errors):
            return
        lines = self.filled_lines()
        if len(lines) < 2:
            raise ValidationError("Enter at least two lines.")
        debit = sum((line.get("debit") or 0 for line in lines), Decimal("0"))
        credit = sum((line.get("credit") or 0 for line in lines), Decimal("0"))
        if debit != credit:
            raise ValidationError(
                f"Debits (${debit:.2f}) must equal credits (${credit:.2f})."
            )


JournalLineFormSet = forms.formset_factory(
    JournalLineForm, formset=BaseJournalLineFormSet, extra=4, max_num=30
)


class AccountForm(forms.ModelForm):
    class Meta:
        model = Account
        fields = ("code", "name", "type", "is_cash", "is_active", "description")
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        instance = self.instance
        if instance.pk and (instance.system_role or instance.lines.exists()):
            self.fields["type"].disabled = True
            self.fields["type"].help_text = (
                "System accounts and accounts with entries cannot change their Type."
            )
        if instance.system_role:
            self.fields["is_active"].disabled = True
        if instance.system_role == Account.Role.UNDEPOSITED_FUNDS:
            self.fields["is_cash"].disabled = True


class GoLiveForm(forms.Form):
    start_date = _date_field(
        label="Books start date",
        help_text=(
            "Usually the date of the bank statement balances below. Every later "
            "entry must be dated on or after this day."
        ),
    )


class BankBalanceForm(forms.Form):
    account = forms.ModelChoiceField(
        queryset=Account.objects.none(),
        required=False,
        widget=forms.HiddenInput,
        error_messages={
            "invalid_choice": "This bank account was changed since the page "
            "loaded. Reload the page to see the current accounts."
        },
    )
    name = forms.CharField(max_length=100, required=False, label="Bank account")
    amount = forms.DecimalField(
        required=False,
        max_digits=12,
        decimal_places=2,
        label="Balance",
        error_messages=AMOUNT_ERRORS,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = bank_accounts()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("account") and not (cleaned.get("name") or "").strip():
            raise ValidationError("Bank accounts need a name.")
        if (
            not cleaned.get("account")
            and cleaned.get("amount")
            and not (cleaned.get("name") or "").strip()
        ):
            raise ValidationError("Name the new bank account.")
        return cleaned


BankBalanceFormSet = forms.formset_factory(BankBalanceForm, extra=1)


class ReverseJournalForm(forms.Form):
    date = _date_field()
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 2}))


class ClubLedgerFilterForm(forms.Form):
    start = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    end = forms.DateField(
        required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    account = forms.ModelChoiceField(
        queryset=Account.objects.all(), required=False, empty_label="All accounts"
    )
    source = forms.ChoiceField(
        choices=(("", "All sources"),) + tuple(JournalEntry.Source.choices),
        required=False,
    )
    q = forms.CharField(required=False, label="Search")

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("start"), cleaned.get("end")
        if start and end and start > end:
            raise ValidationError("The From date must be on or before the To date.")
        return cleaned
