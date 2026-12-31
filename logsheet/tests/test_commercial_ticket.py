import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from logsheet.models import CommercialRide, CommercialTicket, Flight


@pytest.fixture
def commercial_flight(logsheet):
    return Flight.objects.create(logsheet=logsheet, flight_type="intro")


@pytest.mark.django_db
def test_commercial_ticket_default_available():
    ticket = CommercialTicket.objects.create(ticket_number="T-100")

    assert ticket.status == CommercialTicket.Status.AVAILABLE
    assert ticket.flight is None
    assert ticket.redeemed_at is None
    assert ticket.refunded_at is None


@pytest.mark.django_db
def test_redeemed_ticket_requires_flight():
    ticket = CommercialTicket(
        ticket_number="T-101", status=CommercialTicket.Status.REDEEMED
    )

    with pytest.raises(ValidationError, match="Redeemed tickets must be linked"):
        ticket.save()


@pytest.mark.django_db
def test_refunded_ticket_cannot_have_flight(commercial_flight):
    ticket = CommercialTicket(
        ticket_number="T-102",
        status=CommercialTicket.Status.REFUNDED,
        flight=commercial_flight,
    )

    with pytest.raises(ValidationError, match="Refunded tickets cannot be linked"):
        ticket.save()


@pytest.mark.django_db
def test_transition_available_to_redeemed_sets_flight_and_timestamp(commercial_flight):
    ticket = CommercialTicket.objects.create(ticket_number="T-103")

    ticket.transition_to(CommercialTicket.Status.REDEEMED, flight=commercial_flight)
    ticket.refresh_from_db()

    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.flight == commercial_flight
    assert ticket.redeemed_at is not None
    assert ticket.refunded_at is None


@pytest.mark.django_db
def test_transition_redeemed_to_refunded_is_blocked_without_override(commercial_flight):
    ticket = CommercialTicket.objects.create(ticket_number="T-104")
    ticket.transition_to(CommercialTicket.Status.REDEEMED, flight=commercial_flight)

    with pytest.raises(ValidationError, match="Invalid ticket transition"):
        ticket.transition_to(CommercialTicket.Status.REFUNDED)


@pytest.mark.django_db
def test_transition_redeemed_to_refunded_with_override_clears_flight(commercial_flight):
    ticket = CommercialTicket.objects.create(ticket_number="T-105")
    ticket.transition_to(CommercialTicket.Status.REDEEMED, flight=commercial_flight)

    ticket.transition_to(CommercialTicket.Status.REFUNDED, allow_admin_override=True)
    ticket.refresh_from_db()

    assert ticket.status == CommercialTicket.Status.REFUNDED
    assert ticket.flight is None
    assert ticket.refunded_at is not None


@pytest.mark.django_db
def test_commercial_ride_save_redeems_available_ticket(logsheet, active_member):
    flight = Flight.objects.create(
        logsheet=logsheet,
        flight_type="intro",
        pilot=active_member,
        launch_time=timezone.now().time(),
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-106")

    ride = CommercialRide.objects.create(
        flight=flight,
        ticket=ticket,
        commercial_pilot=active_member,
        revenue_amount="120.00",
    )

    ticket.refresh_from_db()
    assert ride.ticket == ticket
    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.flight == flight


@pytest.mark.django_db
def test_commercial_ride_rejects_refunded_ticket(logsheet, active_member):
    flight = Flight.objects.create(
        logsheet=logsheet, flight_type="intro", pilot=active_member
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-107")
    ticket.transition_to(CommercialTicket.Status.REFUNDED, allow_admin_override=True)

    with pytest.raises(ValidationError, match="cannot be refunded"):
        CommercialRide.objects.create(
            flight=flight,
            ticket=ticket,
            commercial_pilot=active_member,
            revenue_amount="120.00",
        )


# ---------------------------------------------------------------------------
# Issue #1259: saving a ride must not take a ticket from another flight.
# ---------------------------------------------------------------------------


@pytest.fixture
def ride_pilot(django_user_model):
    return django_user_model.objects.create_user(
        username="ride-pilot", password="x", membership_status="Full Member"
    )


@pytest.mark.django_db
def test_saving_a_ride_does_not_take_a_ticket_reserved_by_another_pending_flight(
    logsheet, commercial_flight, ride_pilot
):
    other_flight = Flight.objects.create(logsheet=logsheet, flight_type="intro")
    ticket = CommercialTicket.objects.create(
        ticket_number="T-1259-A", flight=commercial_flight
    )

    with pytest.raises(ValidationError, match="already linked to a different flight"):
        CommercialRide.objects.create(
            flight=other_flight, ticket=ticket, commercial_pilot=ride_pilot
        )

    ticket.refresh_from_db()
    assert ticket.flight == commercial_flight
    assert ticket.status == CommercialTicket.Status.AVAILABLE
    assert not CommercialRide.objects.exists()


@pytest.mark.django_db
def test_saving_a_ride_for_a_launched_flight_does_not_redeem_a_ticket_reserved_elsewhere(
    logsheet, commercial_flight, ride_pilot
):
    launched = Flight.objects.create(
        logsheet=logsheet, flight_type="intro", launch_time=timezone.now().time()
    )
    ticket = CommercialTicket.objects.create(
        ticket_number="T-1259-B", flight=commercial_flight
    )

    with pytest.raises(ValidationError, match="already linked to a different flight"):
        CommercialRide.objects.create(
            flight=launched, ticket=ticket, commercial_pilot=ride_pilot
        )

    ticket.refresh_from_db()
    assert ticket.flight == commercial_flight
    assert ticket.status == CommercialTicket.Status.AVAILABLE
    assert ticket.redeemed_at is None


@pytest.mark.django_db
def test_ticket_is_left_unchanged_when_the_ride_fails_validation(
    logsheet, commercial_flight
):
    # No commercial pilot: the ride itself is invalid, after the ticket step.
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-C")

    with pytest.raises(ValidationError, match="commercial_pilot"):
        CommercialRide(flight=commercial_flight, ticket=ticket).save()

    ticket.refresh_from_db()
    assert ticket.flight is None
    assert ticket.status == CommercialTicket.Status.AVAILABLE


@pytest.mark.django_db
def test_ticket_is_not_redeemed_when_a_launched_ride_fails_validation(logsheet):
    launched = Flight.objects.create(
        logsheet=logsheet, flight_type="intro", launch_time=timezone.now().time()
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-D")

    with pytest.raises(ValidationError, match="commercial_pilot"):
        CommercialRide(flight=launched, ticket=ticket).save()

    ticket.refresh_from_db()
    assert ticket.flight is None
    assert ticket.status == CommercialTicket.Status.AVAILABLE
    assert ticket.redeemed_at is None


@pytest.mark.django_db
def test_saving_again_after_a_failed_save_links_the_ticket(
    commercial_flight, ride_pilot
):
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-E")
    ride = CommercialRide(flight=commercial_flight, ticket=ticket)
    with pytest.raises(ValidationError, match="commercial_pilot"):
        ride.save()

    ride.commercial_pilot = ride_pilot
    ride.save()

    ticket.refresh_from_db()
    assert ticket.flight == commercial_flight
    assert ticket.status == CommercialTicket.Status.AVAILABLE
    assert CommercialRide.objects.filter(pk=ride.pk).exists()


@pytest.mark.django_db
def test_saving_again_after_a_failed_save_redeems_the_ticket(logsheet, ride_pilot):
    launched = Flight.objects.create(
        logsheet=logsheet, flight_type="intro", launch_time=timezone.now().time()
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-F")
    ride = CommercialRide(flight=launched, ticket=ticket)
    with pytest.raises(ValidationError, match="commercial_pilot"):
        ride.save()

    ride.commercial_pilot = ride_pilot
    ride.save()

    ticket.refresh_from_db()
    assert ticket.flight == launched
    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.redeemed_at is not None


@pytest.mark.django_db
def test_a_ticket_reserved_since_it_was_loaded_is_not_taken(
    logsheet, commercial_flight, ride_pilot
):
    other_flight = Flight.objects.create(logsheet=logsheet, flight_type="intro")
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-G")
    # Reserved through another instance: `ticket` still shows it unlinked.
    CommercialTicket.objects.filter(pk=ticket.pk).update(flight=commercial_flight)

    with pytest.raises(ValidationError, match="already linked to a different flight"):
        CommercialRide.objects.create(
            flight=other_flight, ticket=ticket, commercial_pilot=ride_pilot
        )

    ticket.refresh_from_db()
    assert ticket.flight == commercial_flight
    assert not CommercialRide.objects.exists()


@pytest.mark.django_db
def test_a_ticket_refunded_since_it_was_loaded_is_not_linked(
    commercial_flight, ride_pilot
):
    ticket = CommercialTicket.objects.create(ticket_number="T-1259-H")
    CommercialTicket.objects.filter(pk=ticket.pk).update(
        status=CommercialTicket.Status.REFUNDED, refunded_at=timezone.now()
    )

    with pytest.raises(ValidationError):
        CommercialRide.objects.create(
            flight=commercial_flight, ticket=ticket, commercial_pilot=ride_pilot
        )

    ticket.refresh_from_db()
    assert ticket.flight is None
    assert ticket.status == CommercialTicket.Status.REFUNDED
    assert not CommercialRide.objects.exists()


# ---------------------------------------------------------------------------
# Issue #1383: a redeemed ticket whose flight was deleted is not used again.
# ---------------------------------------------------------------------------


@pytest.fixture
def ticket_whose_flight_was_deleted(logsheet, ride_pilot):
    """A ticket redeemed on a launched flight that was then deleted."""
    flight = Flight.objects.create(
        logsheet=logsheet,
        flight_type="intro",
        pilot=ride_pilot,
        launch_time=timezone.now().time(),
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-1383")
    CommercialRide.objects.create(
        flight=flight, ticket=ticket, commercial_pilot=ride_pilot
    )
    flight.delete()
    ticket.refresh_from_db()
    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.flight_id is None
    assert not CommercialRide.objects.filter(ticket=ticket).exists()
    return ticket


@pytest.mark.django_db
@pytest.mark.parametrize("launched", [True, False])
def test_a_redeemed_ticket_whose_flight_was_deleted_is_refused_for_another_ride(
    logsheet, ride_pilot, ticket_whose_flight_was_deleted, launched
):
    ticket = ticket_whose_flight_was_deleted
    redeemed_at = ticket.redeemed_at
    another = Flight.objects.create(
        logsheet=logsheet,
        flight_type="intro",
        pilot=ride_pilot,
        launch_time=timezone.now().time() if launched else None,
    )

    with pytest.raises(ValidationError) as refused:
        CommercialRide.objects.create(
            flight=another, ticket=ticket, commercial_pilot=ride_pilot
        )

    assert refused.value.message_dict == {
        "ticket": [CommercialTicket.REDEEMED_FLIGHT_DELETED_MESSAGE]
    }
    assert not CommercialRide.objects.filter(flight=another).exists()
    ticket.refresh_from_db()
    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.flight_id is None
    assert ticket.redeemed_at == redeemed_at


@pytest.mark.django_db
def test_such_a_ticket_can_be_used_once_it_has_been_made_available_again(
    logsheet, ride_pilot, ticket_whose_flight_was_deleted
):
    """What an administrator does in the admin: set the status back."""
    ticket = ticket_whose_flight_was_deleted
    ticket.status = CommercialTicket.Status.AVAILABLE
    ticket.save()
    another = Flight.objects.create(
        logsheet=logsheet,
        flight_type="intro",
        pilot=ride_pilot,
        launch_time=timezone.now().time(),
    )

    CommercialRide.objects.create(
        flight=another, ticket=ticket, commercial_pilot=ride_pilot
    )

    ticket.refresh_from_db()
    assert ticket.status == CommercialTicket.Status.REDEEMED
    assert ticket.flight == another


@pytest.mark.django_db
def test_a_ride_whose_ticket_is_redeemed_on_its_own_flight_can_be_saved_again(
    logsheet, ride_pilot
):
    flight = Flight.objects.create(
        logsheet=logsheet,
        flight_type="intro",
        pilot=ride_pilot,
        launch_time=timezone.now().time(),
    )
    ticket = CommercialTicket.objects.create(ticket_number="T-1383B")
    ride = CommercialRide.objects.create(
        flight=flight, ticket=ticket, commercial_pilot=ride_pilot
    )

    ride.revenue_amount = "95.00"
    ride.save()

    ticket.refresh_from_db()
    assert ticket.flight == flight
