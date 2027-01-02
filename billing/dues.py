"""Monthly dues: who owes them for a month, and charging them in one batch.

Each ``MembershipStatus`` carries a ``monthly_dues`` amount. ``dues_rows`` lists
every member whose status has one above zero, with what the treasurer should
know before charging them, and ``members_without_amount`` lists active members
whose status has no amount yet. ``charge_dues`` posts the reviewed charges.

Dues post as manual charges dated the first of the month. The ``source_key``,
``dues:<year>-<month>:<member id>``, is unique in the database, so a member
can't be charged twice for a month. Charging again after a reversal adds a
counter to the key.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from billing.ledger_services import lock_books
from billing.models import Account, LedgerEntry
from billing.periods import lock_period_for_date
from billing.permissions import require_manual_transaction_access
from billing.services import member_label, post_manual_charge
from members.models import Member
from siteconfig.models import MembershipStatus
from siteconfig.timezone_utils import get_club_today

DUES_ACCOUNT_NAME = "Membership Dues"


@dataclass(frozen=True)
class DuesRow:
    """One member's dues for the month under review."""

    member: Member
    amount: Decimal
    charged: LedgerEntry | None  # This month's dues charge, if still in effect.
    reversals: int  # How many times this month's dues were charged and reversed.
    other_charge: LedgerEntry | None  # A charge that looks like dues entered by hand.
    joined_late: bool  # Joined after the first of the month.

    @property
    def suggested(self):
        """Whether to tick the member for charging unless the treasurer objects."""
        return not (
            self.charged or self.reversals or self.other_charge or self.joined_late
        )


def _month_end(month):
    return (month + timedelta(days=31)).replace(day=1) - timedelta(days=1)


def _key_prefix(month):
    return f"dues:{month:%Y-%m}:"


def default_dues_account():
    """The seeded Membership Dues account, if the club still has one."""
    return Account.objects.filter(
        is_active=True, type=Account.Type.INCOME, name__iexact=DUES_ACCOUNT_NAME
    ).first()


def members_without_amount():
    """Active members whose status has no dues amount, not even zero."""
    return (
        Member.objects.filter(is_active=True)
        .exclude(
            membership_status__in=MembershipStatus.objects.filter(
                Q(monthly_dues__isnull=False) | Q(is_active=False)
            ).values("name")
        )
        .order_by("last_name", "first_name", "username")
    )


def _charges_by_hand(month, account):
    """Unreversed manual charges this month that look like dues, by member."""
    looks_like_dues = Q(member_description__icontains="dues")
    if account is not None:
        looks_like_dues |= Q(journal_entry__lines__account=account)
    entries = (
        LedgerEntry.objects.filter(
            looks_like_dues,
            kind=LedgerEntry.Kind.MANUAL_CHARGE,
            effective_date__range=(month, _month_end(month)),
            reversal__isnull=True,
        )
        .exclude(source_key__startswith="dues:")
        .select_related("ledger")
        .distinct()
    )
    return {entry.ledger.member_id: entry for entry in entries}


def dues_rows(month, account=None):
    """Everyone with dues to pay for ``month`` (its first day), by name."""
    amounts = dict(
        MembershipStatus.objects.filter(monthly_dues__gt=0).values_list(
            "name", "monthly_dues"
        )
    )
    charged, reversals = {}, {}
    for entry in LedgerEntry.objects.filter(
        source_key__startswith=_key_prefix(month)
    ).select_related("ledger", "reversal"):
        member_id = entry.ledger.member_id
        if hasattr(entry, "reversal"):
            reversals[member_id] = reversals.get(member_id, 0) + 1
        else:
            charged[member_id] = entry
    by_hand = _charges_by_hand(month, account)
    return [
        DuesRow(
            member=member,
            amount=amounts[member.membership_status],
            charged=charged.get(member.pk),
            reversals=reversals.get(member.pk, 0),
            other_charge=by_hand.get(member.pk),
            joined_late=bool(member.joined_club and member.joined_club > month),
        )
        for member in Member.objects.filter(membership_status__in=amounts).order_by(
            "last_name", "first_name", "username"
        )
    ]


@transaction.atomic
def charge_dues(*, actor, month, reviewed, book_account=None):
    """Charge dues to the members the treasurer ticked, all or none.

    ``reviewed`` maps each member's id to the amount that was on screen. If a
    member's dues have changed since, or someone has charged them in the
    meantime, nothing posts.

    Raises:
        ValidationError: If nobody was chosen, the month is closed or hasn't
            started, or any one charge can't post.
    """
    require_manual_transaction_access(actor)
    if month != month.replace(day=1):
        raise ValidationError("Dues are charged on the first of a month.")
    if month > get_club_today():
        raise ValidationError(f"{month:%B %Y} hasn't started yet.")
    if not reviewed:
        raise ValidationError("Choose at least one member to charge.")
    lock_books()
    # Also makes two treasurers charging the same month take turns.
    if lock_period_for_date(month):
        raise ValidationError(
            f"The {month:%B %Y} billing period is closed. Reopen it to charge dues."
        )
    rows = {row.member.pk: row for row in dues_rows(month, book_account)}
    entries = []
    for member_id, amount in reviewed.items():
        row = rows.get(member_id)
        if row is None or row.amount != amount:
            raise ValidationError(
                "Dues changed since you opened this page. Nothing was charged. "
                "Check the list again."
            )
        if row.charged:
            raise ValidationError(
                f"{member_label(row.member)} was already charged dues for "
                f"{month:%B %Y}. Nothing was charged. Check the list again."
            )
        key = f"{_key_prefix(month)}{member_id}"
        if row.reversals:
            key = f"{key}:{row.reversals + 1}"
        entries.append(
            post_manual_charge(
                member=row.member,
                actor=actor,
                amount=amount,
                effective_date=month,
                description=f"Monthly dues, {month:%B %Y}",
                reason=f"Monthly dues for status: {row.member.membership_status}.",
                source_key=key,
                book_account=book_account,
            )
        )
    return entries


def recent_months(count=12):
    """The first day of this month and the months before it, newest first."""
    month = get_club_today().replace(day=1)
    months: list[date] = []
    while len(months) < count:
        months.append(month)
        month = (month - timedelta(days=1)).replace(day=1)
    return months
