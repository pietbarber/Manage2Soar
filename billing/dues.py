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

from billing.ledger_services import lock_books, member_books_live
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
    other_charges: tuple[LedgerEntry, ...]  # Look like dues entered by hand.
    joined_late: bool  # Joined after the first of the month.
    account_off: bool  # Login disabled, or not switched on yet.

    @property
    def suggested(self):
        """Whether to tick the member for charging unless the treasurer objects."""
        return not (
            self.charged
            or self.reversals
            or self.other_charges
            or self.joined_late
            or self.account_off
        )

    @property
    def snapshot(self):
        """What the treasurer saw in this row, to compare when they charge it."""
        others = ",".join(str(entry.pk) for entry in self.other_charges)
        return (
            f"{self.amount}-{self.reversals}-{others}"
            f"-{self.joined_late:d}-{self.account_off:d}"
        )


def _month_end(month):
    return (month + timedelta(days=31)).replace(day=1) - timedelta(days=1)


def _key_prefix(month):
    return f"dues:{month:%Y-%m}:"


def default_dues_account():
    """The active income account named Membership Dues, if there is one."""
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
    by_member = {}
    for entry in entries:
        by_member.setdefault(entry.ledger.member_id, []).append(entry)
    return by_member


def dues_rows(month, account=None):
    """Every member whose status has dues above zero, by last name.

    ``month`` is the first day of the month to check for earlier charges. The
    status and amount are today's, whichever month that is.
    """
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
            other_charges=tuple(by_hand.get(member.pk, ())),
            joined_late=bool(member.joined_club and member.joined_club > month),
            account_off=not member.is_active,
        )
        for member in Member.objects.filter(membership_status__in=amounts).order_by(
            "last_name", "first_name", "username"
        )
    ]


@transaction.atomic
def charge_dues(*, actor, month, reviewed, book_account=None):
    """Charge dues to the members the treasurer ticked, all or none.

    ``reviewed`` maps each member's id to the ``DuesRow.snapshot`` that was on
    screen. If a row differs now, such as a new amount or a charge entered by
    hand in the meantime, nothing posts. Once the books are live,
    ``book_account`` is required, so dues don't land in the default account.

    Raises:
        ValidationError: If the actor lacks billing access, nobody was chosen,
            the month is closed or hasn't started, or any one charge can't post.
    """
    require_manual_transaction_access(actor)
    if month != month.replace(day=1):
        raise ValidationError("Dues are charged on the first of a month.")
    if month > get_club_today():
        raise ValidationError(f"{month:%B %Y} hasn't started yet.")
    if not reviewed:
        raise ValidationError("Choose at least one member to charge.")
    lock_books()
    # Checked under the lock, in case Finances Setup has just finished.
    if book_account is None and member_books_live():
        raise ValidationError("Choose an income account. Nothing was charged.")
    # Also makes two treasurers charging the same month take turns.
    if lock_period_for_date(month):
        raise ValidationError(
            f"The {month:%B %Y} billing period is closed. Reopen it to charge dues."
        )
    rows = {row.member.pk: row for row in dues_rows(month, book_account)}
    entries = []
    for member_id, snapshot in reviewed.items():
        row = rows.get(member_id)
        if row is None:
            raise ValidationError(
                "A member you ticked no longer has dues to pay. Nothing was "
                "charged. Check the list again."
            )
        if row.charged:
            raise ValidationError(
                f"{member_label(row.member)} was already charged dues for "
                f"{month:%B %Y}. No new charges were posted. Check the list again."
            )
        if row.snapshot != snapshot:
            raise ValidationError(
                f"{member_label(row.member)}'s dues or notes changed since you "
                "opened this page. Nothing was charged. Check the list again."
            )
        key = f"{_key_prefix(month)}{member_id}"
        if row.reversals:
            key = f"{key}:{row.reversals + 1}"
        entries.append(
            post_manual_charge(
                member=row.member,
                actor=actor,
                amount=row.amount,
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
