"""Forms for the club books pages in ``billing.ledger_views``.

They cover expenses, income, member reimbursements, cash and member transfers,
general journal entries, the chart of accounts, Finances Setup, journal
reversals and the ledger filter.
Apart from ``AccountForm``, which is a model form, they only validate input;
the views pass the cleaned data to ``billing.ledger_services`` for posting,
or, for the ledger filter, use it to narrow the list.

Two helpers are shared with other form modules: ``grouped_account_choices``
is used by ``billing.forms`` and ``AMOUNT_ERRORS`` by
``billing.obligation_forms``.
"""

from decimal import Decimal

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Case, DecimalField, F, Q, Sum, When

from billing.exceptions import OverdrawNotConfirmed
from billing.ledger_services import (
    bank_accounts,
    member_balance_after_debit,
)
from billing.models import Account, JournalEntry, LedgerEntry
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

    def add_post_error(self, exc):
        """Show an error the posting service raised after the form validated."""
        self.add_error(None, exc.messages)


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


def members_with_balance():
    """Ids of members whose ledger balance isn't zero.

    For a subquery: lets the transfer form offer former members whose account
    still needs settling.
    """
    signed = Case(
        When(effect=LedgerEntry.Effect.DEBIT, then=F("amount")),
        default=-F("amount"),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )
    return (
        LedgerEntry.objects.values("ledger__member")
        .annotate(balance=Sum(signed))
        .exclude(balance=0)
        .values("ledger__member")
    )


def members_with_credit():
    """Ids of members whose ledger balance is a credit (the club owes them).

    For a subquery: lets the reimbursement form offer former members who
    still have money coming to them.
    """
    return members_with_balance().filter(balance__lt=0)


# Long enough to read the warning and decide; after that, warn again.
OVERDRAW_MAX_AGE = 60 * 60


class _OverdrawConfirmForm(_EntryDetailsForm):
    """Base for entries that take money out of a member's account balance.

    Taking out more than the member's credit needs confirming. The warning
    carries a signed ``overdraw_token`` naming the member, the amount and the
    balance they would be left with. Ticking ``confirm_overdraw`` counts only
    while the member and amount still match the token, and it hands
    ``confirmed_balance_after`` to the posting service, which rechecks that
    balance under the books lock. Changing the member or the amount, a balance
    change that still leaves them owing, or a token older than
    ``OVERDRAW_MAX_AGE`` brings a fresh warning.

    Subclasses name the field holding that member (``payer_field``), the verb
    the warning uses, and a token salt of their own, so one form's
    confirmation can't be used on another.
    """

    payer_field: str
    overdraw_verb: str
    overdraw_salt: str

    amount = forms.DecimalField(**AMOUNT_FIELD)
    confirm_overdraw = forms.BooleanField(
        required=False,
        widget=forms.HiddenInput,
        label="Post it anyway; the member will owe the club",
    )
    overdraw_token = forms.CharField(required=False, widget=forms.HiddenInput)

    def clean(self):
        cleaned = super().clean()
        member, amount = cleaned.get(self.payer_field), cleaned.get("amount")
        if member is not None and amount is not None:
            self._check_overdraw(cleaned, member, amount)
        self._drop_hidden_tick()
        return cleaned

    def _drop_hidden_tick(self):
        """Forget a tick the page won't show.

        A hidden input re-renders whatever was posted, so without this a tick
        could ride along unseen (say after an invalid amount) and confirm a
        later submit that never showed the warning.
        """
        hidden = isinstance(self.fields["confirm_overdraw"].widget, forms.HiddenInput)
        if hidden and "confirm_overdraw" in self.data:
            data = self.data.copy()
            data.pop("confirm_overdraw")
            self.data = data

    def _check_overdraw(self, cleaned, member, amount):
        """Warn unless this entry's overdraw, if any, was confirmed."""
        self._expired = False
        confirmed = self._confirmed_balance_after(member, amount)
        cleaned["confirmed_balance_after"] = confirmed
        after = member_balance_after_debit(member, amount)
        if after > 0 and after != confirmed:
            if confirmed is not None:
                reason = "Their balance changed since you confirmed."
            elif self._expired:
                reason = "That confirmation expired."
            else:
                reason = ""
            self.warn_overdraw(member, amount, after - amount, after, reason=reason)

    def _confirmed_balance_after(self, member, amount):
        """The balance the treasurer confirmed for this entry, or None.

        Sets ``_expired`` when a ticked confirmation was only too old, so the
        fresh warning can say why it came back.
        """
        token = self.cleaned_data.get("overdraw_token")
        if not token:
            return None
        try:
            payload = signing.loads(
                token, salt=self.overdraw_salt, max_age=OVERDRAW_MAX_AGE
            )
        except signing.SignatureExpired:
            self._expired = bool(self.cleaned_data.get("confirm_overdraw"))
            return None
        except signing.BadSignature:  # Tampered or garbled: just warn again.
            return None
        if payload.get("member") != member.pk or payload.get("amount") != (
            f"{amount:.2f}"
        ):
            return None
        # Same entry as the warning: keep the box on screen if another error
        # sends the form back.
        self.fields["confirm_overdraw"].widget = forms.CheckboxInput()
        if not self.cleaned_data.get("confirm_overdraw"):
            return None
        return Decimal(payload["after"])

    def warn_overdraw(self, member, amount, before, after, reason=""):
        """Show the overdraw warning with an unticked box for this entry.

        ``reason`` leads the message when a confirmation was turned down, so
        the treasurer knows their earlier tick did register.
        """
        data = self.data.copy()
        data["overdraw_token"] = signing.dumps(
            {"member": member.pk, "amount": f"{amount:.2f}", "after": f"{after:.2f}"},
            salt=self.overdraw_salt,
        )
        data.pop("confirm_overdraw", None)
        self.data = data
        self.fields["confirm_overdraw"].widget = forms.CheckboxInput()
        now = (
            f"${-before:,.2f} in credit"
            if before < 0
            else (
                f"${before:,.2f} owed to the club" if before > 0 else "a zero balance"
            )
        )
        lead = f"{reason} " if reason else ""
        self.add_error(
            None,
            f"{lead}{member_label(member)} has {now}. {self.overdraw_verb} ${amount:,.2f} "
            f"leaves them owing the club ${after:,.2f}. Tick the box below "
            "to post it anyway.",
        )

    def add_post_error(self, exc):
        """Show ``OverdrawNotConfirmed`` as a fresh warning; others as usual.

        The service raises it when the balance it read under the books lock
        differs from the one the form checked, so say the balance changed;
        the treasurer may not have confirmed anything yet.
        """
        if isinstance(exc, OverdrawNotConfirmed):
            self.warn_overdraw(
                exc.member,
                exc.amount,
                exc.balance_before,
                exc.balance_after,
                reason="Their balance changed before this could post.",
            )
        else:
            super().add_post_error(exc)


class MemberReimbursementForm(_OverdrawConfirmForm):
    """Cash the club pays a member out of their account balance."""

    payer_field = "member"
    overdraw_verb = "Paying"
    overdraw_salt = "billing.member-reimbursement.overdraw"

    member = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        label="Paid to member",
        help_text="Their member account is debited for this amount.",
    )
    paid_from = forms.ModelChoiceField(queryset=Account.objects.none())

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
            Q(membership_status__in=get_active_membership_statuses())
            | Q(pk__in=members_with_credit())
        ).order_by("last_name", "first_name")
        self.fields["paid_from"].queryset = cash_accounts()


class MemberTransferForm(_OverdrawConfirmForm):
    """Money moved from one member's account balance to another's."""

    payer_field = "from_member"
    overdraw_verb = "Transferring"
    overdraw_salt = "billing.member-transfer.overdraw"

    from_member = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        help_text="Their member account is debited for this amount.",
    )
    to_member = forms.ModelChoiceField(
        queryset=Member.objects.none(),
        help_text="Their member account is credited for this amount.",
    )
    # Shorter than other entries' descriptions, to leave room for "Transfer
    # from <name>: " on the statements.
    memo = forms.CharField(
        max_length=200,
        label="Description",
        help_text="Shown on both members' statements.",
    )
    reference = None  # No check or invoice: the money never leaves the club.

    field_order = (
        "date",
        "from_member",
        "to_member",
        "amount",
        "memo",
        "internal_note",
        "confirm_overdraw",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["confirm_overdraw"].label = (
            "Post it anyway; the sending member will owe the club"
        )
        members = Member.objects.filter(
            Q(membership_status__in=get_active_membership_statuses())
            | Q(pk__in=members_with_balance())
        ).order_by("last_name", "first_name")
        self.fields["from_member"].queryset = members
        self.fields["to_member"].queryset = members

    def clean(self):
        sender = self.cleaned_data.get("from_member")
        if sender is not None and sender == self.cleaned_data.get("to_member"):
            # Checked first: the error drops from_member from cleaned_data, so
            # no overdraw warning appears for a transfer that can't happen.
            self.add_error("from_member", "Choose two different members.")
        return super().clean()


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


# Django refuses a request with more than 1,000 fields; each line has four.
JournalLineFormSet = forms.formset_factory(
    JournalLineForm,
    formset=BaseJournalLineFormSet,
    extra=4,
    max_num=200,
    validate_max=True,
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
