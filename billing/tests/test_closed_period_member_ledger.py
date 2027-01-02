"""Closed billing periods protect the member ledger on their own (issue #1274).

The member-ledger services refuse an entry dated in a closed period whether
or not the club books are live. The tests that take ``configuration`` run
under each of the four configurations the issue lists.
"""

import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, transaction
from django.urls import reverse

from billing import periods
from billing.ledger_services import (
    member_balance_after_debit,
    member_books_live,
    post_member_paid_expense,
    post_member_reimbursement,
    post_member_transfer,
)
from billing.models import (
    Account,
    BillingPeriod,
    BillingPeriodEvent,
    FlightChargeSnapshot,
    JournalEntry,
    Ledger,
    LedgerEntry,
)
from billing.periods import (
    automatic_close_at,
    close_period,
    lock_period_for_date,
    reopen_period,
    require_open_period,
)
from billing.services import (
    correct_flight_charges,
    override_opening_balance,
    post_flight_charges,
    post_guest_payment_pending,
    post_manual_charge,
    post_manual_credit,
    post_manual_payment,
    post_opening_balance,
    remit_guest_payment,
    reverse_manual_entry,
)
from logsheet.models import (
    Airfield,
    Flight,
    Logsheet,
    LogsheetCloseout,
    LogsheetPayment,
    RevisionLog,
)
from logsheet.services import finalize_logsheet_financials
from logsheet.utils.flight_charges import get_billing_allocations
from members.models import Member
from siteconfig.models import BillingPeriodClosePolicy
from siteconfig.timezone_utils import get_club_today

TODAY = get_club_today
CLOSED = "billing period is closed. Reopen the billing period before posting"
CUTOFF = (
    "billing period is past its automatic closing date. To post transactions "
    "dated in that month, close the period on the Billing Periods page and "
    "then reopen it with a reason."
)

CONFIGURATIONS = [
    "member billing only",
    "club accounting on, setup not run",
    "club books live",
    "club accounting switched off after going live",
]


@pytest.fixture(params=CONFIGURATIONS)
def configuration(request, enable_billing_app):
    """Put the site in one of the four configurations; return whether live."""
    if request.param == "club accounting on, setup not run":
        request.getfixturevalue("enable_club_accounting")
    elif request.param != "member billing only":
        request.getfixturevalue("books_started")
        if request.param == "club accounting switched off after going live":
            enable_billing_app.refresh_from_db()
            enable_billing_app.club_accounting_enabled = False
            enable_billing_app.save(update_fields=["club_accounting_enabled"])
    live = member_books_live()
    assert live == (request.param == "club books live")
    return live


@pytest.fixture
def treasurer(db, seeded_treasurer_group):
    member = Member.objects.create_user(
        username="cp-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    member.groups.add(seeded_treasurer_group)
    return member


@pytest.fixture
def member(db):
    return Member.objects.create_user(
        username="cp-member", is_active=True, membership_status="Full Member"
    )


def close_month(treasurer, day):
    return close_period(
        year=day.year, month=day.month, actor=treasurer, reason="Month end"
    )


def manual(member, treasurer, day):
    return dict(
        member=member,
        actor=treasurer,
        amount="10.00",
        effective_date=day,
        description="Club merchandise",
        reason="Member purchase",
    )


def transfer(treasurer, sender, receiver):
    """Post a member transfer dated today; needs live club books."""
    journal = post_member_transfer(
        actor=treasurer,
        date=TODAY(),
        from_member=sender,
        to_member=receiver,
        amount="5.00",
        memo="Shared tow",
        confirmed_balance_after=member_balance_after_debit(sender, Decimal("5.00")),
    )
    assert journal is not None
    return journal


def switch_club_accounting_off(config):
    config.refresh_from_db()
    config.club_accounting_enabled = False
    config.save(update_fields=["club_accounting_enabled"])


def past_the_cutoff(config):
    """Switch on an automatic policy; return a day whose month is past it."""
    config.refresh_from_db()
    config.billing_period_close_policy = BillingPeriodClosePolicy.NTH_WEEKDAY
    config.save(update_fields=["billing_period_close_policy"])
    day = (TODAY().replace(day=1) - timedelta(days=40)).replace(day=15)
    assert not BillingPeriod.objects.filter(
        year=day.year, month=day.month, is_closed=True
    ).exists()
    return day


def make_flight(treasurer, pilot, day):
    airfield, _ = Airfield.objects.get_or_create(
        identifier="KCP1", defaults={"name": "Period Field"}
    )
    logsheet, _ = Logsheet.objects.get_or_create(
        log_date=day,
        airfield=airfield,
        defaults={"created_by": treasurer, "finalized": True},
    )
    return Flight.objects.create(
        logsheet=logsheet,
        pilot=pilot,
        flight_type="solo",
        tow_cost_actual=Decimal("40.00"),
    )


def second_version(flight):
    allocations = get_billing_allocations(flight)
    for allocation in allocations:
        allocation["allocation_version"] = 2
        allocation["source_key"] = f"{allocation['source_key']}:v2"
    return allocations


def refused(call, message=CLOSED):
    before = (
        LedgerEntry.objects.count(),
        JournalEntry.objects.count(),
        FlightChargeSnapshot.objects.count(),
    )
    with pytest.raises(ValidationError) as error:
        call()
    assert message in " ".join(error.value.messages)
    assert before == (
        LedgerEntry.objects.count(),
        JournalEntry.objects.count(),
        FlightChargeSnapshot.objects.count(),
    )
    return error.value


# ---------------------------------------------------------------------------
# A period closed by the treasurer refuses every new entry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "post", [post_manual_charge, post_manual_payment, post_manual_credit]
)
def test_closed_period_refuses_a_manual_posting(configuration, treasurer, member, post):
    close_month(treasurer, TODAY())

    error = refused(lambda: post(**manual(member, treasurer, TODAY())))

    assert f"The {TODAY():%B %Y} billing period is closed." in error.messages[0]


def test_closed_period_refuses_a_manual_reversal(configuration, treasurer, member):
    charge = post_manual_charge(**manual(member, treasurer, TODAY()))
    close_month(treasurer, TODAY())

    refused(
        lambda: reverse_manual_entry(
            entry=charge, actor=treasurer, effective_date=TODAY(), reason="Mistake"
        )
    )

    charge.refresh_from_db()
    assert not hasattr(charge, "reversal")


def test_closed_period_refuses_a_guest_payment_and_its_remittance(
    configuration, treasurer, member
):
    pending = post_guest_payment_pending(
        member=member,
        actor=member,
        amount="100",
        effective_date=TODAY(),
        guest_name="Guest Pilot",
        payment_method="zelle",
        description="Guest flight payment pending",
    )
    close_month(treasurer, TODAY())

    refused(
        lambda: post_guest_payment_pending(
            member=member,
            actor=member,
            amount="50",
            effective_date=TODAY(),
            guest_name="Second Guest",
            payment_method="cash",
            description="Guest flight payment pending",
        )
    )
    refused(
        lambda: remit_guest_payment(
            entry=pending, actor=treasurer, effective_date=TODAY()
        )
    )


def test_closed_period_refuses_flight_charges_and_their_correction(
    configuration, treasurer, member
):
    flight = make_flight(treasurer, member, TODAY())
    other = make_flight(treasurer, member, TODAY())
    post_flight_charges(
        flight=flight, actor=treasurer, allocations=get_billing_allocations(flight)
    )
    close_month(treasurer, TODAY())

    refused(
        lambda: post_flight_charges(
            flight=other, actor=treasurer, allocations=get_billing_allocations(other)
        )
    )
    allocations = get_billing_allocations(flight)
    for allocation in allocations:
        allocation["allocation_version"] = 2
        allocation["source_key"] = f"{allocation['source_key']}:v2"
    with pytest.raises(ValidationError, match="billing period is closed"):
        correct_flight_charges(
            flight=flight,
            actor=treasurer,
            allocations=allocations,
            effective_date=TODAY(),
            reason="Wrong tow height",
        )
    assert LedgerEntry.objects.filter(flight=flight).count() == 1


def test_closed_period_refuses_an_opening_balance_and_its_override(
    configuration, treasurer, member
):
    second = Member.objects.create_user(
        username="cp-second", is_active=True, membership_status="Full Member"
    )
    post_opening_balance(effect="debit", **manual(second, treasurer, TODAY()))
    close_month(treasurer, TODAY())

    refused(
        lambda: post_opening_balance(
            effect="debit", **manual(member, treasurer, TODAY())
        )
    )
    refused(
        lambda: override_opening_balance(
            effect="debit", **{**manual(second, treasurer, TODAY()), "amount": "25.00"}
        )
    )


def test_ledger_page_shows_the_refusal_and_posts_nothing(
    configuration, client, treasurer, member
):
    close_month(treasurer, TODAY())
    client.force_login(treasurer)

    response = client.post(
        reverse("billing:ledger_detail", args=[member.pk]),
        {
            "kind": "manual_charge",
            "amount": "42.50",
            "effective_date": TODAY().isoformat(),
            "description": "Replacement part",
            "reason": "Approved by treasurer",
        },
    )

    assert response.status_code == 200
    assert CLOSED in " ".join(response.context["form"].non_field_errors())
    assert not LedgerEntry.objects.exists()


def test_reversal_from_the_ledger_page_is_refused_with_a_message(
    configuration, client, treasurer, member
):
    charge = post_manual_charge(**manual(member, treasurer, TODAY()))
    close_month(treasurer, TODAY())
    client.force_login(treasurer)

    response = client.post(
        reverse("billing:entry_reverse", args=[charge.pk]),
        {"reason": "Mistake"},
        follow=True,
    )

    assert CLOSED in " ".join(str(m) for m in response.context["messages"])
    assert LedgerEntry.objects.count() == 1


# ---------------------------------------------------------------------------
# Reopening, and a repeat of an entry already posted
# ---------------------------------------------------------------------------


def test_reopened_period_takes_postings_until_it_is_closed_again(
    configuration, treasurer, member
):
    period = close_month(treasurer, TODAY())
    refused(lambda: post_manual_charge(**manual(member, treasurer, TODAY())))

    with pytest.raises(ValidationError):
        reopen_period(period=period, actor=member, reason="Not allowed")
    with pytest.raises(ValidationError, match="reason is required"):
        reopen_period(period=period, actor=treasurer, reason=" ")
    refused(lambda: post_manual_charge(**manual(member, treasurer, TODAY())))

    reopen_period(period=period, actor=treasurer, reason="Late correction")
    charge = post_manual_charge(**manual(member, treasurer, TODAY()))
    assert charge.effective_date == TODAY()
    # The other kinds of entry post again too, not only a manual charge.
    post_manual_payment(**manual(member, treasurer, TODAY()))
    post_manual_credit(**manual(member, treasurer, TODAY()))
    reverse_manual_entry(
        entry=charge, actor=treasurer, effective_date=TODAY(), reason="Mistake"
    )
    pending = post_guest_payment_pending(
        member=member,
        actor=member,
        amount="100",
        effective_date=TODAY(),
        guest_name="Guest Pilot",
        payment_method="zelle",
        description="Guest flight payment pending",
    )
    remit_guest_payment(entry=pending, actor=treasurer, effective_date=TODAY())
    flight = make_flight(treasurer, member, TODAY())
    post_flight_charges(
        flight=flight, actor=treasurer, allocations=get_billing_allocations(flight)
    )
    correct_flight_charges(
        flight=flight,
        actor=treasurer,
        allocations=second_version(flight),
        effective_date=TODAY(),
        reason="Wrong tow height",
    )
    newcomer = Member.objects.create_user(
        username="cp-newcomer", is_active=True, membership_status="Full Member"
    )
    post_opening_balance(effect="debit", **manual(newcomer, treasurer, TODAY()))
    override_opening_balance(
        effect="debit",
        **{**manual(newcomer, treasurer, TODAY()), "amount": "25.00"},
    )

    close_month(treasurer, TODAY())
    refused(lambda: post_manual_payment(**manual(member, treasurer, TODAY())))
    assert list(
        BillingPeriodEvent.objects.filter(period=period)
        .order_by("pk")
        .values_list("action", "actor_id", "reason")
    ) == [
        ("closed", treasurer.pk, "Month end"),
        ("reopened", treasurer.pk, "Late correction"),
        ("closed", treasurer.pk, "Month end"),
    ]


def test_repeat_of_a_posted_source_key_returns_the_entry_after_the_close(
    configuration, treasurer, member
):
    values = {**manual(member, treasurer, TODAY()), "source_key": "cp-repeat-1"}
    first = post_manual_charge(**values)
    close_month(treasurer, TODAY())

    assert post_manual_charge(**values).pk == first.pk
    with pytest.raises(ValidationError, match="different entry"):
        post_manual_charge(**{**values, "amount": "11.00"})
    refused(lambda: post_manual_charge(**{**values, "source_key": "cp-repeat-2"}))
    assert LedgerEntry.objects.count() == 1


def test_posting_into_an_open_month_beside_a_closed_one(
    configuration, treasurer, member
):
    earlier = (TODAY().replace(day=1) - timedelta(days=1)).replace(day=15)
    close_month(treasurer, earlier)

    charge = post_manual_charge(**manual(member, treasurer, TODAY()))

    assert charge.effective_date == TODAY()
    refused(lambda: post_manual_charge(**manual(member, treasurer, earlier)))


# ---------------------------------------------------------------------------
# A period past its automatic cutoff that is not yet marked closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "post", [post_manual_charge, post_manual_payment, post_manual_credit]
)
def test_automatic_cutoff_refuses_a_manual_posting(
    configuration, enable_billing_app, treasurer, member, post
):
    day = past_the_cutoff(enable_billing_app)

    error = refused(lambda: post(**manual(member, treasurer, day)), CUTOFF)

    assert error.messages[0].startswith(f"The {day:%B %Y} billing period is past")
    # The same posting dated this month is taken.
    assert post(**manual(member, treasurer, TODAY())).effective_date == TODAY()


def test_automatic_cutoff_refuses_a_manual_reversal_and_a_remittance(
    configuration, enable_billing_app, treasurer, member
):
    day = (TODAY().replace(day=1) - timedelta(days=40)).replace(day=15)
    charge = post_manual_charge(**manual(member, treasurer, day))
    pending = post_guest_payment_pending(
        member=member,
        actor=member,
        amount="100",
        effective_date=day,
        guest_name="Guest Pilot",
        payment_method="zelle",
        description="Guest flight payment pending",
    )
    assert past_the_cutoff(enable_billing_app) == day

    refused(
        lambda: reverse_manual_entry(
            entry=charge, actor=treasurer, effective_date=day, reason="Mistake"
        ),
        CUTOFF,
    )
    refused(
        lambda: remit_guest_payment(entry=pending, actor=treasurer, effective_date=day),
        CUTOFF,
    )


def test_automatic_cutoff_refuses_all_but_a_flight_charge_correction(
    configuration, enable_billing_app, treasurer, member
):
    """The member ledger follows the club books' rule in every configuration."""
    day = (TODAY().replace(day=1) - timedelta(days=40)).replace(day=15)
    flight = make_flight(treasurer, member, day)
    late = make_flight(treasurer, member, day)
    post_flight_charges(
        flight=flight, actor=treasurer, allocations=get_billing_allocations(flight)
    )
    newcomer = Member.objects.create_user(
        username="cp-newcomer", is_active=True, membership_status="Full Member"
    )
    assert past_the_cutoff(enable_billing_app) == day

    refused(
        lambda: post_flight_charges(
            flight=late, actor=treasurer, allocations=get_billing_allocations(late)
        ),
        CUTOFF,
    )
    refused(
        lambda: post_guest_payment_pending(
            member=member,
            actor=member,
            amount="100",
            effective_date=day,
            guest_name="Guest Pilot",
            payment_method="zelle",
            description="Guest flight payment pending",
        ),
        CUTOFF,
    )
    refused(
        lambda: post_opening_balance(
            effect="debit", **manual(newcomer, treasurer, day)
        ),
        CUTOFF,
    )

    correct_flight_charges(
        flight=flight,
        actor=treasurer,
        allocations=second_version(flight),
        effective_date=day,
        reason="Wrong tow height",
    )

    assert sorted(
        LedgerEntry.objects.filter(flight=flight).values_list("kind", flat=True)
    ) == ["flight_charge", "flight_charge"]
    assert LedgerEntry.objects.filter(kind="reversal", effective_date=day).count() == 1


def test_automatic_cutoff_refuses_an_opening_balance_override(
    configuration, enable_billing_app, treasurer, member
):
    day = (TODAY().replace(day=1) - timedelta(days=40)).replace(day=15)
    post_opening_balance(effect="debit", **manual(member, treasurer, day))
    assert past_the_cutoff(enable_billing_app) == day

    refused(
        lambda: override_opening_balance(
            effect="debit", **{**manual(member, treasurer, day), "amount": "25.00"}
        ),
        CUTOFF,
    )


def test_cutoff_month_is_posted_to_by_closing_it_and_reopening_it(
    configuration, client, enable_billing_app, treasurer, member
):
    """What the refusal tells the treasurer to do works."""
    day = past_the_cutoff(enable_billing_app)
    refused(lambda: post_manual_charge(**manual(member, treasurer, day)), CUTOFF)
    # A refused posting leaves no period row behind, and so no Reopen button.
    assert not BillingPeriod.objects.filter(year=day.year, month=day.month).exists()

    client.force_login(treasurer)
    client.post(
        reverse("billing:period_close"),
        {"year": day.year, "month": day.month, "reason": "To correct"},
    )
    period = BillingPeriod.objects.get(year=day.year, month=day.month)
    assert period.is_closed
    refused(lambda: post_manual_charge(**manual(member, treasurer, day)), CLOSED)
    client.post(
        reverse("billing:period_reopen", args=[period.pk]), {"reason": "Correction"}
    )

    assert post_manual_charge(**manual(member, treasurer, day)).effective_date == day


def test_ledger_page_shows_the_cutoff_refusal(
    configuration, client, enable_billing_app, treasurer, member
):
    day = past_the_cutoff(enable_billing_app)
    client.force_login(treasurer)

    response = client.post(
        reverse("billing:ledger_detail", args=[member.pk]),
        {
            "kind": "payment",
            "amount": "42.50",
            "effective_date": day.isoformat(),
            "description": "Cheque",
            "reason": "Received late",
        },
    )

    assert response.status_code == 200
    assert CUTOFF in " ".join(response.context["form"].non_field_errors())
    assert not LedgerEntry.objects.exists()


def test_posting_is_refused_from_the_cutoff_minute_in_club_time(
    monkeypatch, enable_billing_app, treasurer, member
):
    """The cutoff is 23:59 club time on the close date, not UTC."""
    enable_billing_app.club_timezone = "America/Los_Angeles"
    enable_billing_app.billing_period_close_policy = (
        BillingPeriodClosePolicy.NTH_WEEKDAY
    )
    enable_billing_app.save(
        update_fields=["club_timezone", "billing_period_close_policy"]
    )
    close_at = automatic_close_at(2026, 7)
    assert close_at is not None
    assert (close_at.hour, close_at.minute) == (23, 59)
    assert close_at.utcoffset() == timedelta(hours=-7)
    day = date(2026, 7, 15)

    monkeypatch.setattr(
        periods, "get_club_now", lambda: close_at - timedelta(minutes=1)
    )
    first = post_manual_charge(**manual(member, treasurer, day))
    assert first.effective_date == day

    monkeypatch.setattr(periods, "get_club_now", lambda: close_at)
    refused(lambda: post_manual_charge(**manual(member, treasurer, day)), CUTOFF)


def test_require_open_period_tells_a_marked_close_from_the_cutoff(
    enable_billing_app, treasurer
):
    day = past_the_cutoff(enable_billing_app)

    with pytest.raises(ValidationError, match="past its automatic closing date"):
        require_open_period(day)
    require_open_period(day, allow_automatic_cutoff=True)
    require_open_period(TODAY())

    close_month(treasurer, day)
    with pytest.raises(ValidationError, match="billing period is closed. Reopen"):
        require_open_period(day, allow_automatic_cutoff=True)
    with pytest.raises(ValidationError, match="billing period is closed. Reopen"):
        require_open_period(day)


# ---------------------------------------------------------------------------
# Postings that also reach the club books, and logsheet finalization
# ---------------------------------------------------------------------------


def test_closed_period_refuses_a_member_paid_expense_and_a_reimbursement(
    books_started, enable_billing_app, treasurer, member
):
    post_manual_payment(**{**manual(member, treasurer, TODAY()), "amount": "50.00"})
    close_month(treasurer, TODAY())

    refused(
        lambda: post_member_paid_expense(
            actor=treasurer,
            date=TODAY(),
            member=member,
            expense_account=Account.objects.get(code="520"),
            amount="5",
            memo="Fuel",
        )
    )
    refused(
        lambda: post_member_reimbursement(
            actor=treasurer,
            date=TODAY(),
            member=member,
            paid_from=Account.objects.get(code="110"),
            amount="5",
            memo="Reimbursed overpayment",
        )
    )


@pytest.mark.parametrize("books", ["live", "switched off"])
def test_closed_period_refuses_a_transfer_and_its_reversal_whole(
    books_started, enable_billing_app, treasurer, member, books
):
    receiver = Member.objects.create_user(
        username="cp-receiver", is_active=True, membership_status="Full Member"
    )
    journal = transfer(treasurer, member, receiver)
    if books == "switched off":
        switch_club_accounting_off(enable_billing_app)
    close_month(treasurer, TODAY())

    # Reversing either half reverses both, so a refusal must leave both.
    for half in (journal.member_entry, journal.counterpart_entry):
        refused(
            lambda half=half: reverse_manual_entry(
                entry=half,
                actor=treasurer,
                effective_date=TODAY(),
                reason="Wrong member",
            )
        )
    if books == "live":
        # A transfer needs live books, so only then can a new one be tried.
        refused(lambda: transfer(treasurer, member, receiver))
    assert LedgerEntry.objects.count() == 2


def test_finalizing_a_logsheet_in_a_closed_month_changes_nothing(
    client, enable_billing_app
):
    superuser = Member.objects.create_user(
        username="cp-finalizer",
        treasurer=True,
        is_superuser=True,
        is_active=True,
        membership_status="Full Member",
    )
    day = TODAY()
    logsheet = Logsheet.objects.create(
        log_date=day,
        airfield=Airfield.objects.create(identifier="KCP2", name="Finalize Field"),
        created_by=superuser,
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=superuser,
        flight_type="solo",
        launch_time=datetime(2026, 1, 1, 10).time(),
        landing_time=datetime(2026, 1, 1, 11).time(),
        release_altitude=2000,
        launch_method=Flight.LaunchMethod.WINCH,
        tow_cost_actual=Decimal("20"),
    )
    LogsheetCloseout.objects.create(logsheet=logsheet)
    LogsheetPayment.objects.create(
        logsheet=logsheet, member=superuser, payment_method="account"
    )
    close_month(superuser, day)
    revisions = RevisionLog.objects.count()
    client.force_login(superuser)

    response = client.post(
        reverse("logsheet:manage", args=[logsheet.pk]),
        {"finalize": "1", f"payment_method_{superuser.pk}": "account"},
        follow=True,
    )

    assert CLOSED in " ".join(str(m) for m in response.context["messages"])
    logsheet.refresh_from_db()
    flight.refresh_from_db()
    assert not logsheet.finalized
    # Finalization freezes this fee; a refused one leaves it unset.
    assert flight.instruction_fee_actual is None
    assert not LedgerEntry.objects.exists()
    assert not FlightChargeSnapshot.objects.exists()
    assert RevisionLog.objects.count() == revisions


# ---------------------------------------------------------------------------
# A close and a posting at the same moment, and the order locks are taken in
# ---------------------------------------------------------------------------


def on_own_connection(func, errors):
    """Run func as a separate request would: own connection, own commit."""

    def run():
        try:
            func()
        except Exception as error:  # reported by the test
            errors.append(error)
        finally:
            close_old_connections()
            connection.close()

    return threading.Thread(target=run)


def wait_for_a_blocked_backend():
    """Wait until some connection is waiting for a lock."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.05)
    raise AssertionError("nothing waited for a lock")


def hold_the_period_and_start(call, day, errors):
    """Hold the period of ``day`` on one connection and start ``call`` on another.

    Returns once ``call`` is waiting for a lock, which can only be the
    period. The function returned releases the period and waits for both.
    """
    BillingPeriod.objects.get_or_create(year=day.year, month=day.month)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with transaction.atomic():
            lock_period_for_date(day)
            held.set()
            release.wait(timeout=20)

    holder = on_own_connection(hold, errors)
    worker = on_own_connection(call, errors)
    holder.start()
    assert held.wait(timeout=20)
    worker.start()
    wait_for_a_blocked_backend()

    def finish():
        release.set()
        holder.join(timeout=20)
        worker.join(timeout=20)

    return finish


def race_people():
    treasurer = Member.objects.create_user(
        username="cp-race-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    treasurer.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="billing", codename="can_manage_billing"
        )
    )
    member = Member.objects.create_user(
        username="cp-race-member", is_active=True, membership_status="Full Member"
    )
    return treasurer, member


@pytest.mark.django_db(transaction=True)
def test_close_waits_for_a_posting_that_holds_the_period(enable_billing_app):
    """The posting commits first and the close comes after it, not between."""
    treasurer, member = race_people()
    today = TODAY()
    # The row exists already, so the close can only be waiting for the lock
    # the posting takes on it, not for an uncommitted insert of the row.
    BillingPeriod.objects.create(year=today.year, month=today.month)
    posted = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    errors = []

    def post():
        with transaction.atomic():
            post_manual_charge(**manual(member, treasurer, today))
            posted.set()
            # Hold the transaction, and with it the period row, open.
            release.wait(timeout=20)

    def close():
        close_month(treasurer, today)
        closed.set()

    poster = on_own_connection(post, errors)
    closer = on_own_connection(close, errors)
    poster.start()
    assert posted.wait(timeout=20)
    closer.start()
    wait_for_a_blocked_backend()
    assert not closed.is_set()
    release.set()
    poster.join(timeout=20)
    closer.join(timeout=20)

    assert errors == []
    assert closed.is_set()
    assert LedgerEntry.objects.count() == 1
    assert BillingPeriod.objects.get(year=today.year, month=today.month).is_closed


@pytest.mark.django_db(transaction=True)
def test_posting_waits_for_a_close_and_is_then_refused(enable_billing_app):
    treasurer, member = race_people()
    today = TODAY()
    BillingPeriod.objects.create(year=today.year, month=today.month)
    closing = threading.Event()
    release = threading.Event()
    errors = []
    post_errors = []

    def close():
        with transaction.atomic():
            close_month(treasurer, today)
            closing.set()
            release.wait(timeout=20)

    closer = on_own_connection(close, errors)
    poster = on_own_connection(
        lambda: post_manual_charge(**manual(member, treasurer, today)), post_errors
    )
    closer.start()
    assert closing.wait(timeout=20)
    poster.start()
    wait_for_a_blocked_backend()
    release.set()
    closer.join(timeout=20)
    poster.join(timeout=20)

    assert errors == []
    assert len(post_errors) == 1
    assert CLOSED in " ".join(post_errors[0].messages)
    assert not LedgerEntry.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("service", ["reverse", "remit", "opening", "override"])
def test_services_take_the_period_before_any_row_lock(enable_billing_app, service):
    """While a service waits for the period it holds no ledger or entry row.

    A flow that holds the period and then needs one of those rows (a flight
    charge correction, another posting for the same member) would otherwise
    deadlock with it: with club accounting off there is no books lock to put
    the two in one order.
    """
    treasurer, member = race_people()
    today = TODAY()
    values = manual(member, treasurer, today)
    if service == "reverse":
        row = post_manual_charge(**values)

        def call():
            reverse_manual_entry(
                entry=row, actor=treasurer, effective_date=today, reason="Mistake"
            )

    elif service == "remit":
        row = post_guest_payment_pending(
            member=member,
            actor=member,
            amount="100",
            effective_date=today,
            guest_name="Guest Pilot",
            payment_method="zelle",
            description="Guest flight payment pending",
        )

        def call():
            remit_guest_payment(entry=row, actor=treasurer, effective_date=today)

    elif service == "opening":
        row = Ledger.objects.create(member=member)

        def call():
            post_opening_balance(effect="debit", **values)

    else:
        row = post_opening_balance(effect="debit", **values)

        def call():
            override_opening_balance(effect="debit", **{**values, "amount": "25.00"})

    errors = []
    release = hold_the_period_and_start(call, today, errors)
    try:
        with transaction.atomic():
            # Raises at once if the waiting service already holds the row.
            type(row).objects.select_for_update(nowait=True).get(pk=row.pk)
    finally:
        release()

    assert errors == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("books", ["live", "switched off"])
@pytest.mark.parametrize("half", ["member_entry", "counterpart_entry"])
def test_transfer_reversal_takes_the_period_before_either_half(
    books_started, enable_billing_app, books, half
):
    """Reversing a transfer holds neither half's row while it waits.

    It locks two entry rows, so with club accounting switched off after the
    transfer was made it has the most to hold against a flow that already
    has the period.
    """
    treasurer, sender = race_people()
    receiver = Member.objects.create_user(
        username="cp-race-receiver", is_active=True, membership_status="Full Member"
    )
    journal = transfer(treasurer, sender, receiver)
    if books == "switched off":
        switch_club_accounting_off(enable_billing_app)
    halves = [journal.member_entry_id, journal.counterpart_entry_id]
    errors = []
    release = hold_the_period_and_start(
        lambda: reverse_manual_entry(
            entry=getattr(journal, half),
            actor=treasurer,
            effective_date=TODAY(),
            reason="Wrong member",
        ),
        TODAY(),
        errors,
    )
    try:
        with transaction.atomic():
            # Raises at once if the waiting reversal already holds a half.
            locked = LedgerEntry.objects.select_for_update(nowait=True).filter(
                pk__in=halves
            )
            assert len(locked) == 2
    finally:
        release()

    assert errors == []
    reversed_halves = LedgerEntry.objects.filter(
        kind=LedgerEntry.Kind.REVERSAL
    ).values_list("reverses_id", flat=True)
    assert sorted(reversed_halves) == sorted(halves)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("post", [post_manual_charge, post_opening_balance])
def test_first_entry_takes_the_period_before_it_creates_the_ledger(
    enable_billing_app, post
):
    """A member's first entry does not hold a new ledger row while it waits.

    A logsheet being finalized, or a flight charge correction, holds the
    period and then posts to members; if one of them has no ledger yet it
    would wait for this uncommitted row while this waits for the period.
    """
    treasurer, member = race_people()
    today = TODAY()
    values = manual(member, treasurer, today)
    if post is post_opening_balance:
        values["effect"] = "debit"
    errors = []
    release = hold_the_period_and_start(lambda: post(**values), today, errors)
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '3s'")
            # Waits, and then times out, if the waiting service has already
            # inserted the member's ledger row.
            Ledger.objects.create(member=member)
            transaction.set_rollback(True)
    finally:
        release()

    assert errors == []
    assert LedgerEntry.objects.filter(ledger__member=member).count() == 1


@pytest.mark.django_db(transaction=True)
def test_finalization_takes_the_period_before_the_logsheet_and_flights(
    enable_billing_app,
):
    """A guest remittance holds the period and then needs the flight row."""
    treasurer, member = race_people()
    today = TODAY()
    logsheet = Logsheet.objects.create(
        log_date=today,
        airfield=Airfield.objects.create(identifier="KCP3", name="Order Field"),
        created_by=treasurer,
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=member,
        flight_type="solo",
        tow_cost_actual=Decimal("20.00"),
    )
    errors = []
    release = hold_the_period_and_start(
        lambda: finalize_logsheet_financials(logsheet_id=logsheet.pk, actor=treasurer),
        today,
        errors,
    )
    try:
        with transaction.atomic():
            Logsheet.objects.select_for_update(nowait=True).get(pk=logsheet.pk)
            Flight.objects.select_for_update(nowait=True).get(pk=flight.pk)
    finally:
        release()

    assert errors == []
    logsheet.refresh_from_db()
    assert logsheet.finalized
    assert LedgerEntry.objects.filter(flight=flight).count() == 1
