"""Member ledger services: posting, reversing and reading ``LedgerEntry`` rows.

``post_entry`` is the common path for new entries, and the other ``post_*``
functions validate their arguments and call it; ``reverse_entry`` builds
reversal rows without it. In ``post_entry`` a repeat of a ``source_key`` returns
the existing entry when the ledger, kind, effect, amount, effective date,
flight, correction group, guest name, payment method and remitted entry all
match, and raises ``ValidationError`` when any differs; description, notes
and actor are not compared, and the repeat does not post to the books again.
Writes are refused with ``BillingDisabledError`` when billing is off for the
site.

Once the club books are live, the journal entry for each new member entry is
posted in the same transaction by
``billing.ledger_services.post_member_entry``; while the books are not live
(before Finances Setup, or with club accounting switched off) that call does
nothing. ``post_entry`` and ``reverse_entry`` take the books lock, which does
nothing while club accounting is off, before any row lock of their own.
``billing.ledger_services`` imports this module, so this module imports it
only inside functions.

``logsheet.services`` posts flight charges and pending guest payments from
here, and ``logsheet.views`` calls ``correct_flight_charges``. The manual
posting functions, the opening balance functions, ``remit_guest_payment`` and
``reverse_manual_entry`` require billing access for the actor. ``post_entry``,
``post_charge``, ``post_credit``, ``post_flight_charges``,
``post_guest_payment_pending``, ``correct_flight_charges`` and
``reverse_entry`` do not check it; their callers are responsible for access.

``post_entry`` and ``reverse_entry`` refuse an entry dated in a closed billing
period (``billing.periods.require_open_period``), whether or not the club
books are live. The rule is the one ``billing.ledger_services`` applies to
the club books, judged here on the entry's own ``effective_date`` (the
books judge the date their journal entry gets, which for an entry from
before the books began is the books' start date): a period marked closed (by a treasurer, or by the automatic
close) refuses every new entry, and a period that is past its automatic
cutoff but not yet marked closed refuses every new entry except a flight
charge correction (``correct_flight_charges``: its reversals and its
replacement charges). A repeat of a ``source_key`` that returns the existing
entry is not a new entry and is not checked. A posting that reaches the club
books is checked there as well.

Lock order in every service here: the books lock, then the billing period of
the entry's date, then ledger and entry rows, including the ledger row a
member's first entry creates. ``logsheet.services`` takes the first two in
that order before it locks the logsheet and its flights.
"""

from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q

from billing.exceptions import BillingDisabledError
from billing.models import FlightChargeSnapshot, JournalEntry, Ledger, LedgerEntry
from billing.periods import (
    lock_period_for_correction,
    lock_period_for_date,
    require_open_period,
)
from billing.permissions import require_audit_text, require_manual_transaction_access

MONEY_QUANTUM = Decimal("0.01")
CHARGE_KINDS = {
    LedgerEntry.Kind.FLIGHT_CHARGE,
    LedgerEntry.Kind.MISC_CHARGE,
    LedgerEntry.Kind.MANUAL_CHARGE,
    LedgerEntry.Kind.GUEST_PAYMENT_PENDING,
}
REVERSIBLE_KINDS = set(LedgerEntry.Kind.values) - {LedgerEntry.Kind.REVERSAL}
OPENING_OVERRIDE_KEY_PREFIX = "opening-override:"


def _require_billing_enabled():
    from siteconfig.models import SiteConfiguration

    if not SiteConfiguration.objects.filter(billing_app_enabled=True).exists():
        raise BillingDisabledError("Billing is disabled for this site.")


def _club_today():
    from siteconfig.timezone_utils import get_club_today

    return get_club_today()


def member_label(member):
    """The name billing shows for a member, the same as the rest of the site."""
    return member.full_display_name or member.username


def _money(amount):
    amount = Decimal(str(amount)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise ValidationError("Billing amounts must be greater than zero.")
    return amount


def _post_to_books(
    entry, *, actor, account=None, reference="", allow_automatic_cutoff=False
):
    """Post the club-books side of a new member entry (a no-op before setup)."""
    from billing.ledger_services import post_member_entry

    return post_member_entry(
        entry,
        actor=actor,
        account=account,
        reference=reference,
        allow_automatic_cutoff=allow_automatic_cutoff,
    )


def _lock_books():
    """Queue behind Finances Setup and other club-books writes.

    Taken before any other lock or new entry, so a member entry is either
    counted in the opening entry or posted after it.
    """
    from billing.ledger_services import lock_books

    lock_books()


def _lock_period_before_rows(period_date):
    """Take the period lock ahead of any ledger or entry row lock.

    ``post_entry`` and ``reverse_entry`` lock the period of the entry they
    write. A service that locks a ledger or entry row first, or creates a
    member's ledger row first, and only then reaches that check would hold
    the two in the opposite order to a flow that locks the period first (a
    flight charge correction, a logsheet being finalized, another posting
    for the same member), and the two could deadlock. While club accounting
    is off the books lock is a no-op and does not put them in one order, so
    every service takes the period here, after the books lock and before it
    locks or creates a row. Whether the period is closed is still decided,
    and reported, where the entry is written.
    """
    lock_period_for_date(period_date)


def get_or_create_ledger(member):
    _require_billing_enabled()
    try:
        with transaction.atomic():
            ledger, _ = Ledger.objects.get_or_create(member=member)
            return ledger
    except IntegrityError:
        # Another transaction may have won the one-to-one insert race.
        return Ledger.objects.get(member=member)


def _entry_matches_source_payload(
    entry,
    *,
    ledger,
    kind,
    effect,
    amount,
    effective_date,
    flight=None,
    correction_group=None,
    guest_name="",
    payment_method="",
    remits=None,
):
    return (
        entry.ledger_id == ledger.id
        and entry.kind == kind
        and entry.effect == effect
        and entry.amount == amount
        and entry.effective_date == effective_date
        and entry.flight_id == getattr(flight, "pk", None)
        and entry.correction_group == correction_group
        and entry.guest_name == guest_name
        and entry.payment_method == payment_method
        and entry.remits_id == getattr(remits, "pk", None)
    )


def _validate_existing_source(
    existing,
    *,
    ledger,
    kind,
    effect,
    amount,
    effective_date,
    flight=None,
    correction_group=None,
    guest_name="",
    payment_method="",
    remits=None,
):
    if not existing:
        raise IntegrityError("Source key insert failed without a persisted entry.")
    values_match = _entry_matches_source_payload(
        existing,
        ledger=ledger,
        kind=kind,
        effect=effect,
        amount=amount,
        effective_date=effective_date,
        flight=flight,
        correction_group=correction_group,
        guest_name=guest_name,
        payment_method=payment_method,
        remits=remits,
    )
    if not values_match:
        raise ValidationError("Source key already identifies a different entry.")
    return existing


@transaction.atomic
def post_entry(
    *,
    member,
    actor,
    kind,
    effect,
    amount,
    effective_date,
    description,
    internal_note="",
    source_key=None,
    flight=None,
    correction_group=None,
    guest_name="",
    payment_method="",
    remits=None,
    book_account=None,
    book_reference="",
    post_to_books=True,
    allow_automatic_cutoff=False,
):
    """Post one immutable entry, returning an existing identical source entry.

    Once the club books are live, the matching journal entry posts in the same
    transaction; ``book_account`` overrides the default other side.

    A new entry dated in a closed billing period is refused. With
    ``allow_automatic_cutoff`` only a period marked closed refuses it; that
    argument is the member ledger's and is not passed on to the books.
    The period row stays locked until the transaction ends, so a concurrent
    close waits for this entry; an entry that arrives during a close waits
    for the close and is then refused.
    """
    _require_billing_enabled()
    _lock_books()
    if actor is None:
        raise ValidationError("A posting actor is required.")
    if effective_date > _club_today():
        raise ValidationError("Future effective dates are not allowed.")
    if source_key is not None:
        if not isinstance(source_key, str):
            raise ValidationError("Source keys must be strings.")
        source_key = source_key.strip() or None
    amount = _money(amount)
    _lock_period_before_rows(effective_date)
    ledger = get_or_create_ledger(member)
    if source_key:
        existing = LedgerEntry.objects.filter(source_key=source_key).first()
        if existing:
            values_match = _entry_matches_source_payload(
                existing,
                ledger=ledger,
                kind=kind,
                effect=effect,
                amount=amount,
                effective_date=effective_date,
                flight=flight,
                correction_group=correction_group,
                guest_name=guest_name,
                payment_method=payment_method,
                remits=remits,
            )
            if not values_match:
                raise ValidationError(
                    "Source key already identifies a different entry."
                )
            return existing
    require_open_period(effective_date, allow_automatic_cutoff=allow_automatic_cutoff)
    entry_kwargs = dict(
        ledger=ledger,
        kind=kind,
        effect=effect,
        amount=amount,
        effective_date=effective_date,
        member_description=description,
        internal_note=internal_note,
        created_by=actor,
        source_key=source_key,
        flight=flight,
        correction_group=correction_group,
        guest_name=guest_name,
        payment_method=payment_method,
        remits=remits,
    )
    try:
        with transaction.atomic():
            entry = LedgerEntry.objects.create(**entry_kwargs)
    except IntegrityError:
        if not source_key:
            raise
        existing = LedgerEntry.objects.filter(source_key=source_key).first()
        return _validate_existing_source(
            existing,
            ledger=ledger,
            kind=kind,
            effect=effect,
            amount=amount,
            effective_date=effective_date,
            flight=flight,
            correction_group=correction_group,
            guest_name=guest_name,
            payment_method=payment_method,
            remits=remits,
        )
    if post_to_books:
        _post_to_books(
            entry, actor=actor, account=book_account, reference=book_reference
        )
    return entry


@transaction.atomic
def post_flight_charges(
    *,
    flight,
    actor,
    allocations,
    correction_group=None,
    effective_date=None,
    allow_automatic_cutoff=False,
):
    """Record frozen Logsheet allocations exactly once per billed member."""
    _require_billing_enabled()
    effective_date = effective_date or flight.logsheet.log_date
    posted = []
    for allocation in allocations:
        if Decimal(str(allocation["total"])) <= 0:
            continue
        total = _money(allocation["total"])
        member = allocation["member"]
        version = allocation.get("allocation_version", 1)
        source_key = allocation.get("source_key")
        if not source_key:
            raise ValidationError("Flight allocations must provide a source key.")
        entry = post_entry(
            member=member,
            actor=actor,
            kind=LedgerEntry.Kind.FLIGHT_CHARGE,
            effect=LedgerEntry.Effect.DEBIT,
            amount=total,
            effective_date=effective_date,
            description=f"Flight charge #{flight.pk}",
            source_key=source_key,
            flight=flight,
            correction_group=correction_group,
            post_to_books=False,
            allow_automatic_cutoff=allow_automatic_cutoff,
        )
        snapshot_defaults = {
            "flight": flight,
            "billed_member": member,
            "tow_amount": allocation["tow"],
            "rental_amount": allocation["rental"],
            "instruction_amount": allocation["instruction"],
            "total_amount": total,
            "allocation_rule": allocation.get(
                "allocation_rule", flight.split_type or "full"
            ),
            "allocation_version": version,
            "allocation_snapshot": allocation.get("allocation_snapshot")
            or {"allocation_version": version},
        }
        snapshot, created = FlightChargeSnapshot.objects.get_or_create(
            ledger_entry=entry, defaults=snapshot_defaults
        )
        if not created:
            for field, expected in snapshot_defaults.items():
                actual = (
                    getattr(snapshot, f"{field}_id", None)
                    if field in {"flight", "billed_member"}
                    else getattr(snapshot, field)
                )
                expected_value = (
                    expected.pk if field in {"flight", "billed_member"} else expected
                )
                if actual != expected_value:
                    raise ValidationError(
                        "Existing flight charge snapshot conflicts with allocation."
                    )
        # Revenue splits by the snapshot, so the books post once it exists.
        _post_to_books(
            entry, actor=actor, allow_automatic_cutoff=allow_automatic_cutoff
        )
        posted.append(entry)
    return posted


@transaction.atomic
def correct_flight_charges(*, flight, actor, allocations, effective_date, reason):
    """Replace every active charge for one flight with a complete allocation."""
    _require_billing_enabled()
    _lock_books()
    lock_period_for_correction(effective_date)
    if not allocations:
        raise ValidationError("A correction requires replacement allocations.")
    versions = {allocation.get("allocation_version") for allocation in allocations}
    if len(versions) != 1 or None in versions:
        raise ValidationError("Correction allocations must share one version.")
    version = versions.pop()
    active_ids = list(
        LedgerEntry.objects.filter(
            flight=flight,
            kind=LedgerEntry.Kind.FLIGHT_CHARGE,
            reversal__isnull=True,
        ).values_list("pk", flat=True)
    )
    originals = list(LedgerEntry.objects.select_for_update().filter(pk__in=active_ids))
    if not originals:
        raise ValidationError("The flight has no active charges to correct.")
    current_version = max(
        entry.flight_snapshot.allocation_version for entry in originals
    )
    if version != current_version + 1:
        raise ValidationError("Correction allocations must use the next version.")

    correction_group = uuid4()
    reversals = [
        reverse_entry(
            entry=entry,
            actor=actor,
            effective_date=effective_date,
            reason=reason,
            correction_group=correction_group,
            allow_automatic_cutoff=True,
        )
        for entry in originals
    ]
    replacements = post_flight_charges(
        flight=flight,
        actor=actor,
        allocations=allocations,
        correction_group=correction_group,
        effective_date=effective_date,
        allow_automatic_cutoff=True,
    )
    return reversals, replacements


def post_charge(
    *,
    member,
    actor,
    amount,
    effective_date,
    description,
    kind=LedgerEntry.Kind.MANUAL_CHARGE,
    source_key=None,
    internal_note="",
    flight=None,
    book_account=None,
):
    if kind not in CHARGE_KINDS:
        raise ValidationError("The selected kind is not a charge kind.")
    if kind == LedgerEntry.Kind.FLIGHT_CHARGE and flight is None:
        raise ValidationError("Flight charges must identify a flight.")
    return post_entry(
        member=member,
        actor=actor,
        kind=kind,
        effect=LedgerEntry.Effect.DEBIT,
        amount=amount,
        effective_date=effective_date,
        description=description,
        internal_note=internal_note,
        source_key=source_key,
        flight=flight,
        book_account=book_account,
    )


def post_credit(
    *,
    member,
    actor,
    amount,
    effective_date,
    description,
    kind=LedgerEntry.Kind.PAYMENT,
    source_key=None,
    internal_note="",
    book_account=None,
    book_reference="",
):
    if kind not in {LedgerEntry.Kind.PAYMENT, LedgerEntry.Kind.CREDIT}:
        raise ValidationError("The selected kind is not a credit kind.")
    return post_entry(
        member=member,
        actor=actor,
        kind=kind,
        effect=LedgerEntry.Effect.CREDIT,
        amount=amount,
        effective_date=effective_date,
        description=description,
        internal_note=internal_note,
        source_key=source_key,
        book_account=book_account,
        book_reference=book_reference,
    )


def post_manual_charge(
    *,
    member,
    actor,
    amount,
    effective_date,
    description,
    reason,
    source_key=None,
    book_account=None,
):
    require_manual_transaction_access(actor)
    description = require_audit_text(description, "member description")
    reason = require_audit_text(reason, "reason")
    return post_charge(
        member=member,
        actor=actor,
        amount=amount,
        effective_date=effective_date,
        description=description,
        source_key=source_key,
        internal_note=reason,
        book_account=book_account,
    )


def post_guest_payment_pending(
    *,
    member,
    actor,
    amount,
    effective_date,
    guest_name,
    payment_method,
    description,
    flight=None,
    source_key=None,
):
    """Record a guest liability held by the responsible member."""
    description = require_audit_text(description, "member description")
    guest_name = require_audit_text(guest_name, "guest name")
    if payment_method not in {"cash", "check", "zelle"}:
        raise ValidationError("Choose cash, check, or Zelle for guest payments.")
    return post_entry(
        member=member,
        actor=actor,
        kind=LedgerEntry.Kind.GUEST_PAYMENT_PENDING,
        effect=LedgerEntry.Effect.DEBIT,
        amount=amount,
        effective_date=effective_date,
        description=description,
        source_key=source_key,
        flight=flight,
        guest_name=guest_name,
        payment_method=payment_method,
    )


@transaction.atomic
def remit_guest_payment(
    *, entry, actor, effective_date, reference="", deposit_account=None
):
    """Clear a guest payment in full after treasurer confirmation."""
    require_manual_transaction_access(actor)
    _lock_books()
    _lock_period_before_rows(effective_date)
    original = LedgerEntry.objects.select_for_update().get(pk=entry.pk)
    if original.kind != LedgerEntry.Kind.GUEST_PAYMENT_PENDING:
        raise ValidationError("Only pending guest payments can be remitted.")
    # A reversed collection no longer owes anything; remitting it would
    # record a credit against a liability that no longer exists.
    if hasattr(original, "reversal"):
        raise ValidationError(
            "This guest payment was reversed and can no longer be remitted."
        )
    if hasattr(original, "remittance"):
        raise ValidationError("This guest payment has already been remitted.")
    reference = reference.strip() if isinstance(reference, str) else ""
    return post_entry(
        member=original.ledger.member,
        actor=actor,
        kind=LedgerEntry.Kind.GUEST_REMITTANCE,
        effect=LedgerEntry.Effect.CREDIT,
        amount=original.amount,
        effective_date=effective_date,
        description=f"Guest remittance: {original.guest_name}",
        internal_note=reference,
        source_key=f"guest-remittance:{original.pk}",
        flight=original.flight,
        guest_name=original.guest_name,
        payment_method=original.payment_method,
        remits=original,
        book_account=deposit_account,
        book_reference=reference,
    )


def post_manual_payment(
    *,
    member,
    actor,
    amount,
    effective_date,
    description,
    reason,
    source_key=None,
    book_account=None,
):
    require_manual_transaction_access(actor)
    description = require_audit_text(description, "member description")
    reason = require_audit_text(reason, "reason")
    return post_credit(
        member=member,
        actor=actor,
        amount=amount,
        effective_date=effective_date,
        description=description,
        source_key=source_key,
        internal_note=reason,
        book_account=book_account,
    )


def post_manual_credit(
    *,
    member,
    actor,
    amount,
    effective_date,
    description,
    reason,
    source_key=None,
    book_account=None,
    book_reference="",
):
    require_manual_transaction_access(actor)
    description = require_audit_text(description, "member description")
    reason = require_audit_text(reason, "reason")
    return post_credit(
        member=member,
        actor=actor,
        amount=amount,
        effective_date=effective_date,
        description=description,
        kind=LedgerEntry.Kind.CREDIT,
        source_key=source_key,
        internal_note=reason,
        book_account=book_account,
        book_reference=book_reference,
    )


@transaction.atomic
def post_opening_balance(
    *, member, actor, amount, effect, effective_date, description, reason
):
    require_manual_transaction_access(actor)
    _lock_books()
    description = require_audit_text(description, "member description")
    reason = require_audit_text(reason, "reason")
    if effect not in LedgerEntry.Effect.values:
        raise ValidationError("Opening balance must specify a debit or credit effect.")
    _lock_period_before_rows(effective_date)
    ledger = get_or_create_ledger(member)
    # Lock the ledger row so the "is the ledger empty?" check below holds
    # until this entry is written.
    Ledger.objects.select_for_update().get(pk=ledger.pk)
    entries = LedgerEntry.objects.filter(ledger=ledger)
    if entries.filter(kind=LedgerEntry.Kind.OPENING_BALANCE).exists():
        raise ValidationError(
            "An opening balance has already been posted for this account."
        )
    if entries.exists():
        raise ValidationError(
            "An opening balance must be the first entry on an account; use a "
            "manual charge or general credit instead."
        )
    return post_entry(
        member=member,
        actor=actor,
        kind=LedgerEntry.Kind.OPENING_BALANCE,
        effect=effect,
        amount=amount,
        effective_date=effective_date,
        description=description,
        internal_note=reason,
        # Deterministic key: a double-submit race that slips past the
        # pre-check converges on the winner's row instead of raising an
        # IntegrityError (500).
        source_key=f"opening-balance:{ledger.pk}",
    )


OPENING_BALANCE_OVERRIDE_PREFIX = "Opening balance override: "

#: Longest member description that still fits LedgerEntry.member_description
#: after the override prefix is added at posting time.
_member_description_max_length = LedgerEntry._meta.get_field(
    "member_description"
).max_length
if _member_description_max_length is None:
    raise RuntimeError("LedgerEntry.member_description must define max_length")
OPENING_BALANCE_OVERRIDE_MAX_DESCRIPTION = _member_description_max_length - len(
    OPENING_BALANCE_OVERRIDE_PREFIX
)


@transaction.atomic
def override_opening_balance(
    *, member, actor, amount, effect, effective_date, description, reason
):
    """Adjust an account's opening balance without changing posted history."""
    require_manual_transaction_access(actor)
    _lock_books()
    description = require_audit_text(description, "member description")
    reason = require_audit_text(reason, "reason")
    if len(description) > OPENING_BALANCE_OVERRIDE_MAX_DESCRIPTION:
        raise ValidationError(
            "Member description is too long; it must stay short enough for the "
            "opening balance override prefix."
        )
    if effect not in LedgerEntry.Effect.values:
        raise ValidationError("Opening balance must specify a debit or credit effect.")

    _lock_period_before_rows(effective_date)
    ledger = get_or_create_ledger(member)
    entries = list(LedgerEntry.objects.select_for_update().filter(ledger=ledger))
    if not any(entry.kind == LedgerEntry.Kind.OPENING_BALANCE for entry in entries):
        raise ValidationError(
            "An opening balance must be posted before it can be overridden."
        )

    override_prefix = f"{OPENING_OVERRIDE_KEY_PREFIX}{ledger.pk}:"
    opening_entry_ids = {
        entry.pk
        for entry in entries
        if entry.kind == LedgerEntry.Kind.OPENING_BALANCE
        or (entry.source_key and entry.source_key.startswith(override_prefix))
    }
    current_opening_balance = sum(
        (
            entry.signed_amount
            for entry in entries
            if entry.pk in opening_entry_ids
            or (
                entry.kind == LedgerEntry.Kind.REVERSAL
                and entry.reverses_id in opening_entry_ids
            )
        ),
        Decimal("0.00"),
    )
    target_balance = _money(amount)
    if effect == LedgerEntry.Effect.CREDIT:
        target_balance = -target_balance
    adjustment = target_balance - current_opening_balance
    if adjustment == 0:
        raise ValidationError("The account already has this opening balance.")

    return post_entry(
        member=member,
        actor=actor,
        kind=(
            LedgerEntry.Kind.MANUAL_CHARGE
            if adjustment > 0
            else LedgerEntry.Kind.CREDIT
        ),
        effect=(
            LedgerEntry.Effect.DEBIT if adjustment > 0 else LedgerEntry.Effect.CREDIT
        ),
        amount=abs(adjustment),
        effective_date=effective_date,
        description=f"Opening balance override: {description}",
        internal_note=reason,
        source_key=f"{override_prefix}{uuid4()}",
    )


def reverse_manual_entry(*, entry, actor, effective_date, reason):
    require_manual_transaction_access(actor)
    return reverse_entry(
        entry=entry,
        actor=actor,
        effective_date=effective_date,
        reason=reason,
    )


def _transfer_partner(entry):
    """The other member's half of a transfer, or None for any other entry."""
    if entry.kind != LedgerEntry.Kind.MEMBER_TRANSFER:
        return None
    journal = JournalEntry.objects.select_related(
        "member_entry", "counterpart_entry"
    ).get(Q(member_entry=entry) | Q(counterpart_entry=entry))
    if journal.member_entry_id == entry.pk:
        return journal.counterpart_entry
    return journal.member_entry


@transaction.atomic
def reverse_entry(
    *,
    entry,
    actor,
    effective_date,
    reason,
    correction_group=None,
    allow_automatic_cutoff=False,
):
    """Post the reversal of ``entry`` and return it.

    Reversing either half of a member transfer reverses both, so the two
    members' ledgers can't be left disagreeing.
    """
    _require_billing_enabled()
    _lock_books()
    if actor is None:
        raise ValidationError("A reversal actor is required.")
    if effective_date > _club_today():
        raise ValidationError("Future effective dates are not allowed.")
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError("A reversal reason is required.")
    _lock_period_before_rows(effective_date)
    partner = _transfer_partner(entry)
    # Lock both halves of a transfer in id order, so reversing it from both
    # ledgers at once can't deadlock.
    pks = [entry.pk, partner.pk] if partner else [entry.pk]
    locked = {
        half.pk: half
        for half in LedgerEntry.objects.select_for_update()
        .filter(pk__in=pks)
        .order_by("pk")
    }
    original = locked[entry.pk]
    if original.kind not in REVERSIBLE_KINDS:
        raise ValidationError("A reversal cannot itself be reversed.")
    if (
        original.kind == LedgerEntry.Kind.GUEST_PAYMENT_PENDING
        and hasattr(original, "remittance")
        # A remittance that has itself been reversed no longer clears the
        # collection, so the collection may be reversed again (correction
        # workflow: reverse remittance, then reverse collection).
        and not hasattr(original.remittance, "reversal")
    ):
        raise ValidationError(
            "Reverse the guest remittance before reversing its collection."
        )
    if hasattr(original, "reversal"):
        raise ValidationError("This entry has already been reversed.")
    require_open_period(effective_date, allow_automatic_cutoff=allow_automatic_cutoff)
    reversals = {
        pk: _save_reversal(
            half,
            actor=actor,
            effective_date=effective_date,
            reason=reason,
            correction_group=correction_group,
        )
        for pk, half in locked.items()
    }
    reversal = reversals[entry.pk]
    # For a transfer this posts one journal entry covering both halves.
    _post_to_books(reversal, actor=actor, allow_automatic_cutoff=allow_automatic_cutoff)
    return reversal


def _save_reversal(original, *, actor, effective_date, reason, correction_group):
    reversal = LedgerEntry(
        ledger=original.ledger,
        kind=LedgerEntry.Kind.REVERSAL,
        effect=(
            LedgerEntry.Effect.CREDIT
            if original.effect == LedgerEntry.Effect.DEBIT
            else LedgerEntry.Effect.DEBIT
        ),
        amount=original.amount,
        effective_date=effective_date,
        member_description=f"Reversal: {original.member_description}"[
            : LedgerEntry._meta.get_field("member_description").max_length
        ],
        internal_note=reason,
        created_by=actor,
        reverses=original,
        correction_group=correction_group,
    )
    reversal._service_created = True
    reversal.save()
    return reversal


def get_balance(ledger, as_of=None):
    entries = ledger.entries.all()
    if as_of is not None:
        entries = entries.filter(effective_date__lte=as_of)
    total = sum((entry.signed_amount for entry in entries), Decimal("0"))
    return total.quantize(MONEY_QUANTUM)


def get_statement_rows(ledger):
    """Return entries with the account balance after each posted entry."""
    if ledger is None:
        return []

    from django.db.models import OuterRef, Subquery, Sum

    full_flight_cost = (
        FlightChargeSnapshot.objects.filter(
            flight_id=OuterRef("flight_id"),
            allocation_version=OuterRef("flight_snapshot__allocation_version"),
        )
        .values("flight_id")
        .annotate(total=Sum("total_amount"))
        .values("total")
    )
    entries = list(
        ledger.entries.select_related(
            "created_by", "flight", "flight_snapshot__billed_member"
        )
        .annotate(flight_full_cost=Subquery(full_flight_cost))
        .order_by("effective_date", "created_at", "id")
    )
    flight_ids = {entry.flight_id for entry in entries if entry.flight_id}
    snapshots_by_version = {}
    for snapshot in FlightChargeSnapshot.objects.filter(
        flight_id__in=flight_ids
    ).select_related("billed_member"):
        snapshots_by_version.setdefault(
            (snapshot.flight_id, snapshot.allocation_version), []
        ).append(snapshot)
    counterpart_ids = {
        member_id
        for snapshot in (
            snapshot
            for snapshots in snapshots_by_version.values()
            for snapshot in snapshots
        )
        for member_id in (
            snapshot.allocation_snapshot.get("pilot_id"),
            snapshot.allocation_snapshot.get("split_with_id"),
        )
        if member_id and member_id != snapshot.billed_member_id
    }
    from django.contrib.auth import get_user_model

    counterpart_members = get_user_model().objects.in_bulk(counterpart_ids)

    balance = Decimal("0.00")
    rows = []
    for entry in entries:
        balance += entry.signed_amount
        snapshot = getattr(entry, "flight_snapshot", None)
        split_partners = []
        if snapshot:
            split_partners = [
                counterpart_members[member_id]
                for member_id in (
                    snapshot.allocation_snapshot.get("pilot_id"),
                    snapshot.allocation_snapshot.get("split_with_id"),
                )
                if member_id
                and member_id != snapshot.billed_member_id
                and member_id in counterpart_members
            ]
        rows.append(
            {
                "entry": entry,
                "running_balance": balance,
                "flight_full_cost": entry.flight_full_cost,
                "flight_split_partners": split_partners,
            }
        )
    return rows
