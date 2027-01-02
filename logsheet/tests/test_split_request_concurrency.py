"""A split approval and a billing-period close that race each other.

Each thread uses its own database connection and commits on its own, the way
two requests at the same moment would, so these tests use transaction=True.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Permission
from django.db import close_old_connections, connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing import periods
from billing.models import BillingPeriod
from billing.services import post_flight_charges
from logsheet.models import Airfield, Flight, FlightSplitRequest, Logsheet
from logsheet.utils.flight_charges import get_billing_allocations
from members.models import Member
from siteconfig.models import MembershipStatus, SiteConfiguration
from siteconfig.timezone_utils import get_club_today

pytestmark = pytest.mark.django_db(transaction=True)


def threaded(func):
    """Run func on its own database connection, as a separate request would."""

    def run(*args):
        close_old_connections()
        try:
            return func(*args)
        finally:
            close_old_connections()
            connection.close()

    return run


def test_split_approval_and_period_close_at_once_do_not_deadlock(monkeypatch):
    config = SiteConfiguration.objects.first() or SiteConfiguration.objects.create(
        club_name="Race Club", domain_name="race.example.com", club_abbreviation="RC"
    )
    config.billing_app_enabled = True
    config.save(update_fields=["billing_app_enabled"])
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    treasurer = Member.objects.create_user(
        username="pc-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    treasurer.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="billing", codename="can_manage_billing"
        )
    )
    pilot = Member.objects.create_user(
        username="pc-pilot", is_active=True, membership_status="Full Member"
    )
    partner = Member.objects.create_user(
        username="pc-partner", is_active=True, membership_status="Full Member"
    )
    log_date = get_club_today()
    logsheet = Logsheet.objects.create(
        log_date=log_date,
        airfield=Airfield.objects.create(identifier="KPC1", name="Race Field"),
        created_by=treasurer,
        finalized=True,
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=pilot,
        flight_type="solo",
        tow_cost_actual=Decimal("20.00"),
    )
    post_flight_charges(
        flight=flight, actor=treasurer, allocations=get_billing_allocations(flight)
    )
    # Posting the charge above has already made the month's period row, which
    # the member ledger locks for every entry.
    period, _ = BillingPeriod.objects.get_or_create(
        year=log_date.year, month=log_date.month
    )
    split_request = FlightSplitRequest.objects.create(
        flight=flight,
        requester=pilot,
        requested_member=partner,
        split_type="even",
        reason="Shared flight",
        allocation_version=1,
        expires_at=timezone.now() + timedelta(days=7),
    )

    period_locked = threading.Event()
    approval_resuming = threading.Event()
    original = periods.lock_period_for_date
    original_unresolved = periods.unresolved_split_requests_for_period

    def slow(period_date):
        assert period_locked.wait(5), "period close did not acquire its lock"
        approval_resuming.set()
        return original(period_date)

    def signal_period_lock(*args, **kwargs):
        period_locked.set()
        assert approval_resuming.wait(5), "approval did not resume"
        return original_unresolved(*args, **kwargs)

    monkeypatch.setattr(periods, "lock_period_for_date", slow)
    monkeypatch.setattr(
        periods, "unresolved_split_requests_for_period", signal_period_lock
    )

    @threaded
    def approve():
        client = Client()
        client.force_login(Member.objects.get(pk=partner.pk))
        return client.post(
            reverse("logsheet:flight_split_request_detail", args=[split_request.token]),
            {"decision": "accept"},
        ).status_code

    @threaded
    def close():
        periods.close_period(
            year=log_date.year,
            month=log_date.month,
            actor=Member.objects.get(pk=treasurer.pk),
            reason="Month reconciled",
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        approved = executor.submit(approve)
        closed = executor.submit(close)
        with pytest.raises(periods.UnresolvedSplitRequestsError):
            closed.result()
        assert approved.result() == 302

    # Close kept the period open, then approval acquired the lock and applied the split.
    period.refresh_from_db()
    assert not period.is_closed
    split_request.refresh_from_db()
    assert split_request.status == FlightSplitRequest.Status.ACCEPTED


def test_split_approval_does_not_lock_the_flight_while_it_waits_for_a_period():
    """Approval locks its request, not the flight the request is joined to.

    The correction it posts locks today's billing period. A guest remittance
    holds that period and then needs the flight row its entry points at, so
    an approval that held the flight while waiting would deadlock with it.
    """
    config = SiteConfiguration.objects.first() or SiteConfiguration.objects.create(
        club_name="Race Club", domain_name="race.example.com", club_abbreviation="RC"
    )
    config.billing_app_enabled = True
    config.save(update_fields=["billing_app_enabled"])
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    treasurer = Member.objects.create_user(
        username="pf-treasurer",
        treasurer=True,
        is_active=True,
        membership_status="Full Member",
    )
    treasurer.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="billing", codename="can_manage_billing"
        )
    )
    pilot = Member.objects.create_user(
        username="pf-pilot", is_active=True, membership_status="Full Member"
    )
    partner = Member.objects.create_user(
        username="pf-partner", is_active=True, membership_status="Full Member"
    )
    today = get_club_today()
    # Last month, so the flight's period and today's are different rows.
    log_date = today.replace(day=1) - timedelta(days=1)
    logsheet = Logsheet.objects.create(
        log_date=log_date,
        airfield=Airfield.objects.create(identifier="KPF1", name="Flight Field"),
        created_by=treasurer,
        finalized=True,
    )
    flight = Flight.objects.create(
        logsheet=logsheet,
        pilot=pilot,
        flight_type="solo",
        tow_cost_actual=Decimal("20.00"),
    )
    post_flight_charges(
        flight=flight, actor=treasurer, allocations=get_billing_allocations(flight)
    )
    split_request = FlightSplitRequest.objects.create(
        flight=flight,
        requester=pilot,
        requested_member=partner,
        split_type="even",
        reason="Shared flight",
        allocation_version=1,
        expires_at=timezone.now() + timedelta(days=7),
    )
    BillingPeriod.objects.get_or_create(year=today.year, month=today.month)
    held = threading.Event()
    release = threading.Event()

    @threaded
    def hold_todays_period():
        with transaction.atomic():
            periods.lock_period_for_date(today)
            held.set()
            release.wait(20)

    @threaded
    def approve():
        client = Client()
        client.force_login(Member.objects.get(pk=partner.pk))
        return client.post(
            reverse("logsheet:flight_split_request_detail", args=[split_request.token]),
            {"decision": "accept"},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        holding = executor.submit(hold_todays_period)
        assert held.wait(20)
        approved = executor.submit(approve)
        try:
            deadline = time.monotonic() + 15
            while True:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                        "current_database() AND wait_event_type = 'Lock'"
                    )
                    if cursor.fetchone()[0]:
                        break
                assert time.monotonic() < deadline, "the approval never waited"
                time.sleep(0.05)
            with transaction.atomic():
                # Raises at once if the waiting approval holds the flight.
                Flight.objects.select_for_update(nowait=True).get(pk=flight.pk)
        finally:
            release.set()
        holding.result()
        assert approved.result() == 302

    split_request.refresh_from_db()
    assert split_request.status == FlightSplitRequest.Status.ACCEPTED
