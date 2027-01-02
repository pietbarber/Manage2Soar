"""Models for member billing, the club books and club obligations.

Three groups live here. The member ledger is ``Ledger``, ``LedgerEntry`` and
``FlightChargeSnapshot``, with ``BillingPeriod`` and its ``BillingPeriodEvent``
audit records. The double-entry club books are ``Account``, ``JournalEntry``
and ``JournalLine``. The obligations checklist is ``ClubObligation`` and
``ObligationCompletion``.

Posted rows (ledger entries, flight charge snapshots, journal entries and
journal lines) refuse edits and deletes in ``save`` and ``delete``, and
database triggers installed by the migrations reject updates and deletes on
their tables. Snapshots and journal records also refuse ``bulk_create``.
Mistakes are corrected by posting reversals. ``save`` rejects a journal entry
or line unless ``_service_created`` is set on the instance, which
``billing.ledger_services`` does when it posts.

Ledger entries are meant to be created through ``billing.services``, which
also posts the club-books side once the books are live; saving a
``LedgerEntry`` directly writes only the member-ledger row.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class SnapshotManager(models.Manager):
    def bulk_create(self, *args, **kwargs):
        raise ValidationError(
            "Flight charge snapshots must be created through the billing service."
        )


class Ledger(models.Model):
    """The immutable financial history belonging to one member."""

    member = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="billing_ledger",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Billing ledger for {self.member}"

    @property
    def balance(self):
        from billing.services import get_balance

        return get_balance(self)


class BillingPeriod(models.Model):
    """The mutable closed/open state for one calendar billing month."""

    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    is_closed = models.BooleanField(default=False)

    class Meta:
        permissions = (("can_manage_billing", "Can manage member billing"),)
        constraints = [
            models.UniqueConstraint(
                fields=("year", "month"), name="billing_period_unique_month"
            ),
            models.CheckConstraint(
                condition=models.Q(month__gte=1, month__lte=12),
                name="billing_period_month_valid",
            ),
        ]
        ordering = ("-year", "-month")

    def __str__(self):
        return (
            f"{self.year}-{self.month:02d} ({'closed' if self.is_closed else 'open'})"
        )


class BillingPeriodEvent(models.Model):
    """An audit record of a ``BillingPeriod`` being closed or reopened.

    Each event stores the ``action``, the ``reason`` given for it and the
    ``actor`` who performed it. ``actor`` is null when the period was closed
    automatically by the configured close policy. Events are listed newest
    first.
    """

    class Action(models.TextChoices):
        CLOSED = "closed", "Closed"
        REOPENED = "reopened", "Reopened"

    period = models.ForeignKey(
        BillingPeriod, on_delete=models.CASCADE, related_name="events"
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    reason = models.TextField()
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="billing_period_events",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class LedgerEntry(models.Model):
    """One posted line in a member's billing ``Ledger``.

    Entries are immutable. ``save`` refuses to update an existing row and
    ``delete`` always raises, and database triggers reject queryset-level
    updates and deletes as well. A mistake is corrected by posting a
    ``REVERSAL`` entry that points at the original through ``reverses``.

    ``kind`` says what the entry is and ``effect`` whether it is a debit or a
    credit. ``amount`` is always positive; ``signed_amount`` gives it with a
    sign. Charges, pending guest payments and reimbursements (money the club
    paid out to the member) are debits; payments, credits and guest
    remittances are credits. An opening balance may be either, and
    a reversal takes the opposite effect of the entry it reverses. A member
    transfer is a pair of entries: a debit for the member the money comes from
    and a credit for the member it goes to, tied together by the
    ``JournalEntry`` that links to both.

    Some kinds carry required links: a flight charge must reference its
    ``flight``, and a guest remittance must reference, through ``remits``, the
    pending guest payment it clears. ``source_key``, when set, is unique, and
    a ledger holds at most one opening balance. These rules are enforced in
    ``clean`` and by database constraints.
    """

    class Kind(models.TextChoices):
        FLIGHT_CHARGE = "flight_charge", "Flight charge"
        MISC_CHARGE = "misc_charge", "Miscellaneous charge"
        MANUAL_CHARGE = "manual_charge", "Manual charge"
        PAYMENT = "payment", "Payment"
        CREDIT = "credit", "Credit"
        OPENING_BALANCE = "opening_balance", "Opening balance"
        GUEST_PAYMENT_PENDING = "guest_payment_pending", "Guest payment pending"
        GUEST_REMITTANCE = "guest_remittance", "Guest payment remittance"
        REIMBURSEMENT = "reimbursement", "Reimbursement paid"
        MEMBER_TRANSFER = "member_transfer", "Member transfer"
        REVERSAL = "reversal", "Reversal"

    class Effect(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    ledger = models.ForeignKey(
        Ledger,
        on_delete=models.PROTECT,
        related_name="entries",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    effect = models.CharField(max_length=6, choices=Effect.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    effective_date = models.DateField()
    member_description = models.CharField(max_length=255)
    internal_note = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_billing_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    source_key = models.CharField(max_length=160, blank=True, null=True)
    correction_group = models.UUIDField(blank=True, null=True, db_index=True)
    flight = models.ForeignKey(
        "logsheet.Flight",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="billing_entries",
    )
    reverses = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="reversal",
    )
    remits = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="remittance",
    )
    guest_name = models.CharField(max_length=150, blank=True)
    payment_method = models.CharField(
        max_length=10,
        choices=(
            ("cash", "Cash"),
            ("check", "Check"),
            ("zelle", "Zelle"),
        ),
        blank=True,
    )

    class Meta:
        ordering = ("effective_date", "created_at", "id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="billing_entry_amount_positive",
            ),
            models.UniqueConstraint(
                fields=("source_key",),
                condition=models.Q(source_key__isnull=False),
                name="billing_entry_source_key_unique",
            ),
            models.UniqueConstraint(
                fields=("ledger",),
                condition=models.Q(kind="opening_balance"),
                name="billing_one_opening_balance_per_ledger",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        kind__in=(
                            "flight_charge",
                            "misc_charge",
                            "manual_charge",
                            "guest_payment_pending",
                            "reimbursement",
                        ),
                        effect="debit",
                    )
                    | models.Q(
                        kind__in=("payment", "credit", "guest_remittance"),
                        effect="credit",
                    )
                    | models.Q(kind="opening_balance")
                    | models.Q(kind="member_transfer")
                    | models.Q(kind="reversal")
                ),
                name="billing_entry_kind_effect_valid",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="reversal") | models.Q(reverses__isnull=False),
                name="billing_reversal_has_original",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="flight_charge")
                | models.Q(flight__isnull=False),
                name="billing_flight_charge_has_flight",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind="guest_remittance")
                | models.Q(remits__isnull=False),
                name="billing_guest_remittance_has_collection",
            ),
            # Only guest remittances may reference a collection; any other
            # kind (e.g. a manual credit) must leave `remits` unset so the
            # remittance link stays a faithful guest-collection ledger.
            models.CheckConstraint(
                condition=models.Q(kind="guest_remittance")
                | models.Q(remits__isnull=True),
                name="billing_remits_only_guest_remittance",
            ),
        ]
        indexes = [
            models.Index(
                fields=("ledger", "effective_date", "created_at", "id"),
                name="billing_entry_statement_idx",
            ),
            models.Index(fields=("kind",), name="billing_entry_kind_idx"),
        ]

    def clean(self):
        """Validate the rules that depend on the entry's ``kind``.

        Checks that the effect matches the kind, that flight charges, guest
        payments, guest remittances and reversals carry the links and details
        they require, and that a reversal mirrors its original (same ledger,
        same amount, opposite effect). A reversal is accepted only when the
        ``_service_created`` flag is set on the instance, which
        ``billing.services.reverse_entry`` does.

        Raises:
            ValidationError: If any of those rules is broken.
        """
        super().clean()
        debit_kinds = {
            self.Kind.FLIGHT_CHARGE,
            self.Kind.MISC_CHARGE,
            self.Kind.MANUAL_CHARGE,
            self.Kind.REIMBURSEMENT,
        }
        credit_kinds = {self.Kind.PAYMENT, self.Kind.CREDIT}
        if self.kind == self.Kind.GUEST_PAYMENT_PENDING:
            if self.effect != self.Effect.DEBIT:
                raise ValidationError("Pending guest payments must be debits.")
            if not self.guest_name.strip():
                raise ValidationError("A guest name is required.")
            if not self.payment_method:
                raise ValidationError("A guest payment method is required.")
        if self.kind == self.Kind.GUEST_REMITTANCE:
            if self.effect != self.Effect.CREDIT:
                raise ValidationError("Guest remittances must be credits.")
            if not self.remits_id:
                raise ValidationError(
                    "A guest remittance must identify its collection."
                )
            collection = self.remits
            if collection.kind != self.Kind.GUEST_PAYMENT_PENDING:
                raise ValidationError("A remittance must clear a guest payment.")
            if collection.ledger_id != self.ledger_id:
                raise ValidationError("A remittance must use the collection ledger.")
            if collection.amount != self.amount:
                raise ValidationError("Guest remittance must be for the full amount.")
        if self.remits_id and self.kind != self.Kind.GUEST_REMITTANCE:
            raise ValidationError(
                "Only a guest remittance may reference a collection via remits."
            )
        if self.kind in debit_kinds and self.effect != self.Effect.DEBIT:
            raise ValidationError("Charges and reimbursements must be debits.")
        if self.kind in credit_kinds and self.effect != self.Effect.CREDIT:
            raise ValidationError("Payment and credit entries must be credits.")
        if self.kind == self.Kind.REVERSAL and not self.reverses_id:
            raise ValidationError("A reversal must identify the original entry.")
        if self.kind == self.Kind.FLIGHT_CHARGE and not self.flight_id:
            raise ValidationError("Flight charges must identify a flight.")
        if self.kind == self.Kind.REVERSAL:
            if not getattr(self, "_service_created", False):
                raise ValidationError(
                    "Reversals must be created through billing services."
                )
            original = self.reverses
            if original.ledger_id != self.ledger_id:
                raise ValidationError("A reversal must use the original ledger.")
            if original.amount != self.amount:
                raise ValidationError("A reversal must match the original amount.")
            if original.effect == self.effect:
                raise ValidationError("A reversal must have the opposite effect.")

    def save(self, *args, **kwargs):
        """Insert a new entry after full validation.

        Only the ledger row is written here; posting to the club books is
        done by ``billing.services``, which is the intended way to create
        entries.

        Raises:
            ValidationError: If the entry has already been saved (posted
                entries cannot be edited) or fails validation.
        """
        if self.pk:
            raise ValidationError("Posted billing entries cannot be edited.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Always raise ``ValidationError``: posted entries cannot be deleted."""
        raise ValidationError("Posted billing entries cannot be deleted.")

    @property
    def signed_amount(self):
        """The amount with a sign: positive for a debit, negative for a credit."""
        if self.effect == self.Effect.CREDIT:
            return -self.amount
        return self.amount

    def __str__(self):
        return f"{self.get_kind_display()}: {self.amount}"


class FlightChargeSnapshot(models.Model):
    """Frozen Logsheet allocation evidence for a posted flight charge."""

    ledger_entry = models.OneToOneField(
        LedgerEntry,
        on_delete=models.PROTECT,
        related_name="flight_snapshot",
    )
    flight = models.ForeignKey("logsheet.Flight", on_delete=models.PROTECT)
    billed_member = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    tow_amount = models.DecimalField(max_digits=12, decimal_places=2)
    rental_amount = models.DecimalField(max_digits=12, decimal_places=2)
    instruction_amount = models.DecimalField(max_digits=12, decimal_places=2)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    allocation_rule = models.CharField(max_length=50)
    allocation_version = models.PositiveIntegerField()
    allocation_snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    objects = SnapshotManager()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(tow_amount__gte=0)
                    & models.Q(rental_amount__gte=0)
                    & models.Q(instruction_amount__gte=0)
                    & models.Q(total_amount__gt=0)
                ),
                name="billing_snapshot_amounts_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    tow_amount=models.F("total_amount")
                    - models.F("rental_amount")
                    - models.F("instruction_amount")
                ),
                name="billing_snapshot_components_equal_total",
            ),
        ]

    def clean(self):
        super().clean()
        if self.ledger_entry_id and self.total_amount != self.ledger_entry.amount:
            raise ValidationError("Snapshot total must match the ledger entry amount.")
        if not self.ledger_entry_id:
            raise ValidationError("A snapshot must identify a ledger entry.")
        entry = self.ledger_entry
        if entry.kind != LedgerEntry.Kind.FLIGHT_CHARGE:
            raise ValidationError("Snapshots require a flight charge entry.")
        if entry.ledger.member_id != self.billed_member_id:
            raise ValidationError("Snapshot member must match the ledger member.")
        if entry.flight_id != self.flight_id:
            raise ValidationError("Snapshot flight must match the ledger entry flight.")
        if (
            self.tow_amount + self.rental_amount + self.instruction_amount
            != self.total_amount
        ):
            raise ValidationError("Snapshot components must equal the total amount.")

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Flight charge snapshots cannot be edited.")
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Flight charge snapshots cannot be deleted.")


class Account(models.Model):
    """One account in the club's double-entry chart of accounts."""

    class Type(models.TextChoices):
        ASSET = "asset", "Asset"
        LIABILITY = "liability", "Liability"
        EQUITY = "equity", "Equity"
        INCOME = "income", "Income"
        EXPENSE = "expense", "Expense"

    class Role(models.TextChoices):
        MEMBER_RECEIVABLES = "member_receivables", "Member receivables"
        UNDEPOSITED_FUNDS = "undeposited_funds", "Undeposited funds"
        GENERAL_FUND = "general_fund", "General fund"
        OPENING_BALANCE_EQUITY = "opening_balance_equity", "Opening balance equity"
        TOW_REVENUE = "tow_revenue", "Tow revenue"
        RENTAL_REVENUE = "rental_revenue", "Glider rental revenue"
        INSTRUCTION_REVENUE = "instruction_revenue", "Instruction revenue"
        DEFAULT_CHARGE_REVENUE = "default_charge_revenue", "Default charge revenue"
        GUEST_FLIGHT_REVENUE = "guest_flight_revenue", "Guest flight revenue"
        MEMBER_CREDITS = "member_credits", "Member credits and discounts"
        BAD_DEBT = "bad_debt", "Bad debt and write-offs"

    DEBIT_NORMAL_TYPES = frozenset({Type.ASSET, Type.EXPENSE})
    ROLE_TYPES = {
        Role.MEMBER_RECEIVABLES: {Type.ASSET},
        Role.UNDEPOSITED_FUNDS: {Type.ASSET},
        Role.GENERAL_FUND: {Type.EQUITY},
        Role.OPENING_BALANCE_EQUITY: {Type.EQUITY},
        Role.TOW_REVENUE: {Type.INCOME},
        Role.RENTAL_REVENUE: {Type.INCOME},
        Role.INSTRUCTION_REVENUE: {Type.INCOME},
        Role.DEFAULT_CHARGE_REVENUE: {Type.INCOME},
        Role.GUEST_FLIGHT_REVENUE: {Type.INCOME},
        Role.MEMBER_CREDITS: {Type.EXPENSE, Type.INCOME},
        Role.BAD_DEBT: {Type.EXPENSE},
    }

    code = models.CharField(max_length=20, unique=True)
    name = models.CharField(max_length=100)
    type = models.CharField(max_length=10, choices=Type.choices)
    is_cash = models.BooleanField(
        default=False,
        verbose_name="Cash or bank account",
        help_text="A bank or cash account that money can be deposited to or paid from.",
    )
    system_role = models.CharField(
        max_length=32, choices=Role.choices, blank=True, null=True, unique=True
    )
    is_active = models.BooleanField(default=True, verbose_name="Active")
    description = models.TextField(blank=True)

    class Meta:
        ordering = ("code",)
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(is_cash=True) | models.Q(type="asset"),
                name="billing_account_cash_is_asset",
            ),
        ]

    def __str__(self):
        return f"{self.code} {self.name}"

    @property
    def is_debit_normal(self):
        return self.type in self.DEBIT_NORMAL_TYPES

    def clean(self):
        super().clean()
        if self.is_cash and self.type != self.Type.ASSET:
            raise ValidationError("Only asset accounts can be cash accounts.")
        if self.system_role and self.type not in self.ROLE_TYPES[self.system_role]:
            raise ValidationError(
                f"The {self.get_system_role_display()} role needs a "
                f"{' or '.join(sorted(self.ROLE_TYPES[self.system_role]))} account."
            )
        if self.system_role and not self.is_active:
            raise ValidationError("System accounts cannot be deactivated.")
        if self.system_role == self.Role.MEMBER_RECEIVABLES and self.is_cash:
            raise ValidationError("Member receivables cannot be a cash account.")
        if self.system_role == self.Role.UNDEPOSITED_FUNDS and not self.is_cash:
            raise ValidationError("Undeposited Funds must stay a cash account.")
        if self.pk:
            previous = (
                Account.objects.filter(pk=self.pk).values("type", "system_role").first()
            )
            if (
                previous
                and previous["system_role"]
                and previous["system_role"] != self.system_role
            ):
                raise ValidationError("System accounts keep their role.")
            if previous and previous["type"] != self.type and self.lines.exists():
                raise ValidationError(
                    "An account with posted entries cannot change type."
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.system_role:
            raise ValidationError("System accounts cannot be deleted.")
        return super().delete(*args, **kwargs)


class ServiceOnlyManager(models.Manager):
    def bulk_create(self, *args, **kwargs):
        raise ValidationError(
            "Journal records must be posted through the ledger service."
        )


class JournalEntry(models.Model):
    """An immutable, balanced double-entry transaction in the club books."""

    class Source(models.TextChoices):
        MANUAL = "manual", "Manual"
        MEMBER_POSTING = "member_posting", "Member posting"
        OPENING = "opening", "Opening balances"
        REVERSAL = "reversal", "Reversal"
        RECURRING = "recurring", "Recurring"
        CLOSING = "closing", "Year-end closing"

    date = models.DateField()
    memo = models.CharField(max_length=255)
    payee = models.CharField(max_length=150, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    internal_note = models.TextField(blank=True)
    source = models.CharField(max_length=20, choices=Source.choices)
    member_entry = models.OneToOneField(
        LedgerEntry,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="journal_entry",
    )
    # The receiving member's entry, when this posts a transfer between members
    # or reverses one. ``member_entry`` is then the sending member's.
    counterpart_entry = models.OneToOneField(
        LedgerEntry,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="counterpart_journal_entry",
    )
    reverses = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="reversal",
    )
    source_key = models.CharField(max_length=160, blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_journal_entries",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    objects = ServiceOnlyManager()

    class Meta:
        ordering = ("date", "created_at", "id")
        verbose_name_plural = "journal entries"
        constraints = [
            models.UniqueConstraint(
                fields=("source_key",),
                condition=models.Q(source_key__isnull=False),
                name="billing_journal_source_key_unique",
            ),
            models.CheckConstraint(
                condition=~models.Q(source="reversal")
                | models.Q(reverses__isnull=False),
                name="billing_journal_reversal_has_original",
            ),
            models.CheckConstraint(
                condition=models.Q(counterpart_entry__isnull=True)
                | models.Q(member_entry__isnull=False),
                name="billing_journal_counterpart_has_member_entry",
            ),
        ]
        indexes = [
            models.Index(
                fields=("date", "created_at", "id"), name="billing_journal_date_idx"
            ),
        ]

    def __str__(self):
        return f"Journal entry #{self.pk} ({self.date}): {self.memo}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Posted journal entries cannot be edited.")
        if not getattr(self, "_service_created", False):
            raise ValidationError(
                "Journal entries must be posted through the ledger service."
            )
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Posted journal entries cannot be deleted.")


class JournalLine(models.Model):
    """One debit or credit line of a journal entry."""

    entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, related_name="lines"
    )
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="lines")
    debit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="journal_lines",
    )
    memo = models.CharField(max_length=255, blank=True)
    objects = ServiceOnlyManager()

    class Meta:
        ordering = ("entry", "id")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(debit__gt=0, credit=0) | models.Q(debit=0, credit__gt=0)
                ),
                name="billing_journal_line_one_side",
            ),
        ]
        indexes = [
            models.Index(fields=("account", "entry"), name="billing_jline_account_idx"),
        ]

    def __str__(self):
        side = f"Dr {self.debit}" if self.debit else f"Cr {self.credit}"
        return f"{self.account}: {side}"

    @property
    def signed_amount(self):
        """Debit-positive amount, the usual trial-balance convention."""
        return self.debit - self.credit

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Posted journal lines cannot be edited.")
        if not getattr(self, "_service_created", False):
            raise ValidationError(
                "Journal lines must be posted through the ledger service."
            )
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Posted journal lines cannot be deleted.")


def validate_reminder_days(value):
    """Accept a comma-separated list of whole days, such as "60, 30, 7"."""
    parse_reminder_days(value)


def parse_reminder_days(value):
    """Return the reminder lead days as a sorted list, largest first."""
    days = set()
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or int(part) < 1 or int(part) > 730:
            raise ValidationError(
                "Enter whole numbers of days from 1 to 730, separated by commas."
            )
        days.add(int(part))
    return sorted(days, reverse=True)


class ClubObligation(models.Model):
    """A recurring piece of club paperwork, such as a tax or state filing."""

    name = models.CharField(max_length=200)
    agency = models.CharField(
        max_length=200,
        blank=True,
        help_text="Who it is filed with or paid to, such as the IRS.",
    )
    instructions = models.TextField(
        blank=True,
        help_text="How to complete it: website, account to use, forms, tips.",
    )
    link = models.URLField(
        blank=True, help_text="The website where it is filed or paid."
    )
    interval_months = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        help_text="How often it repeats, in months. Leave blank for one-time items.",
    )
    next_due_date = models.DateField()
    responsible = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="club_obligations",
        help_text="Who gets the reminders. Leave blank to remind the treasurers.",
    )
    reminder_days = models.CharField(
        max_length=100,
        default="60, 30, 7",
        blank=True,
        validators=[validate_reminder_days],
        help_text=(
            "Days before the due date to send reminders, separated by commas. "
            "Leave blank to remind only on the due date."
        ),
    )
    expected_cost = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive obligations are kept for their history but not reminded.",
    )
    # Reminder state for the current due date. Both reset when it moves.
    reminder_stage_sent = models.PositiveSmallIntegerField(blank=True, null=True)
    last_reminded_on = models.DateField(blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("next_due_date", "name")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(interval_months__isnull=True)
                | models.Q(interval_months__gte=1),
                name="club_obligation_interval_positive",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def reminder_day_list(self):
        return parse_reminder_days(self.reminder_days)


class ObligationCompletion(models.Model):
    """One completed cycle of a club obligation, kept as its history."""

    obligation = models.ForeignKey(
        ClubObligation, on_delete=models.PROTECT, related_name="completions"
    )
    due_date = models.DateField(help_text="The due date this completion satisfied.")
    completed_on = models.DateField()
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
    )
    amount_paid = models.DecimalField(
        max_digits=12, decimal_places=2, blank=True, null=True
    )
    confirmation = models.CharField(max_length=200, blank=True)
    document_link = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-due_date", "-recorded_at")

    def __str__(self):
        return f"{self.obligation} completed {self.completed_on:%Y-%m-%d}"
