from datetime import date
from unittest.mock import patch

import pytest
from django.urls import reverse

from logsheet.models import AircraftMeister, Glider, MaintenanceIssue, Towplane
from members.models import Member
from notifications.models import Notification


@pytest.mark.django_db
def test_maintenance_issue_create_notifies_meisters_immediately():
    """Issue #463: Notifications should be sent immediately on issue creation,
    not waiting for logsheet finalization.
    """
    from logsheet.models import Airfield, Logsheet

    meister = Member.objects.create(username="meister1", email="m1@example.com")
    glider = Glider.objects.create(make="Schleicher", model="ASW", n_number="G-TEST1")
    AircraftMeister.objects.create(glider=glider, member=meister)

    # Create a logsheet (required for maintenance issues)
    airfield = Airfield.objects.create(name="Test Field", identifier="TEST")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=meister,
        finalized=False,
    )

    # Mock send_mail to avoid actual email sending
    with patch("logsheet.signals.send_mail"):
        # Create an issue - should notify IMMEDIATELY (Issue #463)
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=meister,
            logsheet=logsheet,
            description="wingtip damage",
            grounded=False,
        )

    # Issue #463: Should have notification immediately, even before finalization
    notes = Notification.objects.filter(user=meister, dismissed=False)
    assert notes.exists(), "Notification should be sent immediately on issue creation"
    n = notes.first()
    assert n is not None
    assert "wingtip damage" in n.message
    # URL should point to the maintenance list per spec
    assert reverse("logsheet:maintenance_issues") in (n.url or "")


@pytest.mark.django_db
def test_maintenance_issue_sends_email_immediately():
    """Issue #463: Email should be sent immediately when maintenance issue is created."""
    from logsheet.models import Airfield, Logsheet

    meister = Member.objects.create(
        username="meister_email", email="meister@example.com"
    )
    glider = Glider.objects.create(
        make="Schempp-Hirth", model="Discus", n_number="N123AB"
    )
    AircraftMeister.objects.create(glider=glider, member=meister)

    airfield = Airfield.objects.create(name="Test Field Email", identifier="TSTE")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=meister,
        finalized=False,
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        # Create an issue - should send email immediately
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=meister,
            logsheet=logsheet,
            description="landing gear issue",
            grounded=True,
        )

        # Verify email was sent
        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]

        # Check email subject contains grounded warning and full aircraft string
        assert "GROUNDED" in call_kwargs["subject"]
        assert str(glider) in call_kwargs["subject"]

        # Check recipient
        assert "meister@example.com" in call_kwargs["recipient_list"]

        # Check email content
        assert "landing gear issue" in call_kwargs["message"]
        assert "landing gear issue" in call_kwargs["html_message"]


@pytest.mark.django_db
def test_maintenance_issue_email_squawk_no_grounded_prefix():
    """Verify squawk (non-grounded) issues send emails without GROUNDED prefix."""
    from logsheet.models import Airfield, Logsheet

    meister = Member.objects.create(username="meister_squawk", email="sq@example.com")
    glider = Glider.objects.create(make="Rolladen", model="LS4", n_number="N456CD")
    AircraftMeister.objects.create(glider=glider, member=meister)

    airfield = Airfield.objects.create(name="Test Field Squawk", identifier="TSQU")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=meister,
        finalized=False,
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=meister,
            logsheet=logsheet,
            description="minor scratch",
            grounded=False,  # Not grounded
        )

        mock_send_mail.assert_called_once()
        call_kwargs = mock_send_mail.call_args[1]

        # Should NOT have GROUNDED in subject for squawks
        assert "GROUNDED" not in call_kwargs["subject"]


@pytest.mark.django_db
def test_maintenance_issue_resolve_notifies_meisters():
    from logsheet.models import Airfield, Logsheet

    meister = Member.objects.create(username="meister2", email="m2@example.com")
    resolver = Member.objects.create(username="resolver", email="r@example.com")
    glider = Glider.objects.create(make="Schleicher", model="ASW", n_number="G-TEST2")
    AircraftMeister.objects.create(glider=glider, member=meister)

    # Create a logsheet
    airfield = Airfield.objects.create(name="Test Field 2", identifier="TST2")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=meister,
        finalized=True,
    )

    # Create issue - will immediately create notification and send email (Issue #463)
    with patch("logsheet.signals.send_mail"):  # Mock to avoid actual email
        issue = MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=resolver,
            logsheet=logsheet,
            description="brake check",
            grounded=False,
        )

    # Clear initial notification from creation
    Notification.objects.all().delete()

    # Resolve it - this should send a resolution notification
    issue.resolved = True
    issue.resolved_by = resolver
    issue.save()

    notes = Notification.objects.filter(user=meister, dismissed=False)
    assert notes.exists()
    n = notes.order_by("-created_at").first()
    assert n is not None
    assert "resolved" in n.message.lower()
    assert reverse("logsheet:maintenance_issues") in (n.url or "")


@pytest.mark.django_db
def test_maintenance_notification_dedupe():
    """Test that duplicate notifications are not created for identical issues."""
    from logsheet.models import Airfield, Logsheet

    meister = Member.objects.create(username="meister3", email="m3@example.com")
    glider = Glider.objects.create(make="Schleicher", model="ASW", n_number="G-TEST3")
    AircraftMeister.objects.create(glider=glider, member=meister)

    # Create a logsheet
    airfield = Airfield.objects.create(name="Test Field 3", identifier="TST3")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=meister,
        finalized=False,
    )

    with patch("logsheet.signals.send_mail"):  # Mock to avoid actual email
        # Create two separate issues with identical descriptions
        # Issue #463: Both creations will trigger immediate notifications
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=meister,
            logsheet=logsheet,
            description="battery low",
            grounded=False,
        )
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=meister,
            logsheet=logsheet,
            description="battery low",
            grounded=False,
        )

    notes = Notification.objects.filter(
        user=meister, dismissed=False, message__contains="battery low"
    )
    # Dedupe should create exactly one notification despite two issues with identical descriptions
    # The deduplication check in signals.py prevents duplicate notifications
    assert (
        notes.count() == 1
    ), f"Expected 1 notification due to deduplication, got {notes.count()}"


@pytest.mark.django_db
def test_maintenance_issue_no_email_when_no_meisters():
    """Verify no email is sent when there are no meisters assigned to the aircraft."""
    from logsheet.models import Airfield, Logsheet

    reporter = Member.objects.create(username="reporter", email="rep@example.com")
    glider = Glider.objects.create(make="DG", model="DG-300", n_number="N789EF")
    # No meister assigned to this glider

    airfield = Airfield.objects.create(name="Test Field No Meister", identifier="TSNM")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22),
        airfield=airfield,
        created_by=reporter,
        finalized=False,
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=reporter,
            logsheet=logsheet,
            description="canopy latch issue",
            grounded=False,
        )

        # Email should NOT be sent when no meisters
        mock_send_mail.assert_not_called()


# =============================================================================
# Issue #1155 — immediate towpilot notification for towplane issues
# =============================================================================


def _seed_active_membership():
    from siteconfig.models import MembershipStatus

    MembershipStatus.objects.update_or_create(
        name="Full Member", defaults={"is_active": True}
    )


def _seed_site_config(domain="demo.manage2soar.com"):
    from siteconfig.models import SiteConfiguration

    config = SiteConfiguration.objects.first()
    if config is None:
        SiteConfiguration.objects.create(
            club_name="Demo Club",
            domain_name=domain,
            club_abbreviation="DC",
        )
    else:
        config.club_name = "Demo Club"
        config.domain_name = domain
        config.club_abbreviation = "DC"
        config.save()


@pytest.mark.django_db
def test_towplane_issue_notifies_towpilot_mailing_list():
    """Issue #1155: a mailing list composed solely of towpilots gets one email."""
    from logsheet.models import Airfield, Logsheet
    from siteconfig.models import MailingList, MailingListCriterion

    _seed_active_membership()
    _seed_site_config()
    MailingList.objects.create(
        name="towpilots",
        description="Tow pilots",
        is_active=True,
        criteria=[MailingListCriterion.TOWPILOT],
    )

    towpilot = Member.objects.create(
        username="tp_list",
        email="tp_list@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    towplane = Towplane.objects.create(name="Club C-172", n_number="NTOWA")
    airfield = Airfield.objects.create(name="List Field", identifier="TLST")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=towpilot,
            logsheet=logsheet,
            description="brake pedal soft",
            grounded=False,
        )

    # One email to the list address, not one per member
    mock_send_mail.assert_called_once()
    assert mock_send_mail.call_args[1]["recipient_list"] == [
        "towpilots@demo.manage2soar.com"
    ]
    # The towpilot subscriber also gets the in-app notification
    assert Notification.objects.filter(
        user=towpilot, dismissed=False, message__contains="brake pedal soft"
    ).exists()


@pytest.mark.django_db
def test_towplane_issue_notifies_individual_towpilots_without_list():
    """Issue #1155: without a towpilot list, each towpilot is emailed directly."""
    from logsheet.models import Airfield, Logsheet

    _seed_active_membership()
    towpilot = Member.objects.create(
        username="tp_ind",
        email="tp_ind@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    towplane = Towplane.objects.create(name="Club C-150", n_number="NTOWB")
    airfield = Airfield.objects.create(name="Ind Field", identifier="TIND")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=towpilot,
            logsheet=logsheet,
            description="low oil pressure",
            grounded=False,
        )

    mock_send_mail.assert_called_once()
    assert mock_send_mail.call_args[1]["recipient_list"] == ["tp_ind@example.com"]
    assert Notification.objects.filter(
        user=towpilot, dismissed=False, message__contains="low oil pressure"
    ).exists()


@pytest.mark.django_db
def test_towplane_issue_skips_disabled_towpilot_in_individual_fallback():
    """Issue #1155: a disabled towpilot with an active membership status is
    excluded from the individual fallback, matching get_subscribers()."""
    from logsheet.models import Airfield, Logsheet

    _seed_active_membership()
    disabled_towpilot = Member.objects.create(
        username="tp_disabled",
        email="tp_disabled@example.com",
        membership_status="Full Member",
        is_active=False,
        towpilot=True,
    )
    towplane = Towplane.objects.create(name="Club C-152", n_number="NTOWE")
    airfield = Airfield.objects.create(name="Dis Field", identifier="TDSB")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=disabled_towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=disabled_towpilot,
            logsheet=logsheet,
            description="cowl flap stuck",
            grounded=False,
        )

    # No eligible audience: no email to the disabled account
    mock_send_mail.assert_not_called()
    assert not Notification.objects.filter(user=disabled_towpilot).exists()


@pytest.mark.django_db
def test_towplane_issue_skips_mixed_audience_mailing_list():
    """Issue #1155: a list with non-towpilot subscribers is not towpilot-only."""
    from logsheet.models import Airfield, Logsheet
    from siteconfig.models import MailingList, MailingListCriterion

    _seed_active_membership()
    _seed_site_config()
    MailingList.objects.create(
        name="ops",
        description="Ops crew",
        is_active=True,
        criteria=[MailingListCriterion.TOWPILOT, MailingListCriterion.DUTY_OFFICER],
    )

    towpilot = Member.objects.create(
        username="tp_mix",
        email="tp_mix@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    duty_officer = Member.objects.create(
        username="do_mix",
        email="do_mix@example.com",
        membership_status="Full Member",
        is_active=True,
        duty_officer=True,
    )
    towplane = Towplane.objects.create(name="Club PA-22", n_number="NTOWC")
    airfield = Airfield.objects.create(name="Mix Field", identifier="TMIX")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=towpilot,
            logsheet=logsheet,
            description="tailwheel pressure low",
            grounded=False,
        )

    recipient_lists = [
        call[1].get("recipient_list", []) for call in mock_send_mail.call_args_list
    ]
    # The mixed list is not used; the individual towpilot fallback fires
    assert ["ops@demo.manage2soar.com"] not in recipient_lists
    assert ["tp_mix@example.com"] in recipient_lists
    # The duty officer subscriber is not part of the towpilot audience
    assert not Notification.objects.filter(user=duty_officer, dismissed=False).exists()
    assert Notification.objects.filter(
        user=towpilot, dismissed=False, message__contains="tailwheel pressure"
    ).exists()


@pytest.mark.django_db
def test_towplane_issue_without_meisters_still_notifies_towpilot():
    """Issue #1155: no meisters assigned must not suppress the towpilot notice."""
    from logsheet.models import Airfield, Logsheet

    _seed_active_membership()
    towpilot = Member.objects.create(
        username="tp_nom",
        email="tp_nom@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    # Towplane with no AircraftMeister assigned
    towplane = Towplane.objects.create(name="Club C-172B", n_number="NTOWD")
    airfield = Airfield.objects.create(name="Nom Field", identifier="TNOM")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=towpilot,
            logsheet=logsheet,
            description="soft brake",
            grounded=False,
        )

    mock_send_mail.assert_called_once()
    assert mock_send_mail.call_args[1]["recipient_list"] == ["tp_nom@example.com"]
    assert Notification.objects.filter(
        user=towpilot, dismissed=False, message__contains="soft brake"
    ).exists()


@pytest.mark.django_db
def test_glider_issue_does_not_notify_towpilot_audience():
    """Issue #1155: the towpilot audience only applies to towplane issues."""
    from logsheet.models import Airfield, Logsheet

    _seed_active_membership()
    towpilot = Member.objects.create(
        username="tp_glid",
        email="tp_glid@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    meister = Member.objects.create(
        username="meister_glid",
        email="meister_glid@example.com",
    )
    glider = Glider.objects.create(make="Schleicher", model="ASW", n_number="NGLD1")
    AircraftMeister.objects.create(glider=glider, member=meister)
    airfield = Airfield.objects.create(name="Glid Field", identifier="TGLD")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            glider=glider,
            reported_by=towpilot,
            logsheet=logsheet,
            description="canopy seal leak",
            grounded=False,
        )

    # Only the meister's email goes out
    mock_send_mail.assert_called_once()
    assert mock_send_mail.call_args[1]["recipient_list"] == ["meister_glid@example.com"]
    assert not Notification.objects.filter(user=towpilot, dismissed=False).exists()


@pytest.mark.django_db
def test_towplane_issue_uses_full_audience_list_over_subset_list():
    """Issue #1155: a list whose subscribers are only a SUBSET of towpilots
    (e.g. a treasurer who also tows) must not shadow the list that reaches
    the full towpilot audience."""
    from logsheet.models import Airfield, Logsheet
    from siteconfig.models import MailingList, MailingListCriterion

    _seed_active_membership()
    _seed_site_config()
    # Sorts before "towpilots" and contains only the treasurer, who also
    # flies towplanes.
    MailingList.objects.create(
        name="treasurers",
        description="Treasurer",
        is_active=True,
        sort_order=10,
        criteria=[MailingListCriterion.TREASURER],
    )
    MailingList.objects.create(
        name="towpilots",
        description="Tow pilots",
        is_active=True,
        sort_order=20,
        criteria=[MailingListCriterion.TOWPILOT],
    )

    treasurer_towpilot = Member.objects.create(
        username="treas_tow",
        email="treas_tow@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
        treasurer=True,
    )
    other_towpilot = Member.objects.create(
        username="tp_other",
        email="tp_other@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    towplane = Towplane.objects.create(name="Club C-172C", n_number="NTOWF")
    airfield = Airfield.objects.create(name="Subset Field", identifier="TSUB")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=treasurer_towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=treasurer_towpilot,
            logsheet=logsheet,
            description="oil level low",
            grounded=False,
        )

    recipient_lists = [
        call[1].get("recipient_list", []) for call in mock_send_mail.call_args_list
    ]
    # The subset list is skipped; the list matching the full audience is used
    assert ["treasurers@demo.manage2soar.com"] not in recipient_lists
    assert ["towpilots@demo.manage2soar.com"] in recipient_lists
    mock_send_mail.assert_called_once()
    # Both towpilots (list subscribers) get the in-app notification
    assert Notification.objects.filter(
        user=treasurer_towpilot, dismissed=False, message__contains="oil level low"
    ).exists()
    assert Notification.objects.filter(
        user=other_towpilot, dismissed=False, message__contains="oil level low"
    ).exists()


@pytest.mark.django_db
def test_towplane_issue_individual_fallback_when_only_subset_list():
    """Issue #1155: when no list reaches the full towpilot audience, the
    individual fallback must still reach every towpilot."""
    from logsheet.models import Airfield, Logsheet
    from siteconfig.models import MailingList, MailingListCriterion

    _seed_active_membership()
    _seed_site_config()
    MailingList.objects.create(
        name="treasurers",
        description="Treasurer",
        is_active=True,
        criteria=[MailingListCriterion.TREASURER],
    )

    treasurer_towpilot = Member.objects.create(
        username="treas_only",
        email="treas_only@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
        treasurer=True,
    )
    other_towpilot = Member.objects.create(
        username="tp_only",
        email="tp_only@example.com",
        membership_status="Full Member",
        is_active=True,
        towpilot=True,
    )
    towplane = Towplane.objects.create(name="Club DA-40", n_number="NTOWG")
    airfield = Airfield.objects.create(name="OnlySub Field", identifier="TOLS")
    logsheet = Logsheet.objects.create(
        log_date=date(2025, 10, 22), airfield=airfield, created_by=treasurer_towpilot
    )

    with patch("logsheet.signals.send_mail") as mock_send_mail:
        MaintenanceIssue.objects.create(
            towplane=towplane,
            reported_by=treasurer_towpilot,
            logsheet=logsheet,
            description="hydraulic leak",
            grounded=False,
        )

    recipient_lists = [
        call[1].get("recipient_list", []) for call in mock_send_mail.call_args_list
    ]
    # The subset list is not used; both towpilots are emailed individually
    assert ["treasurers@demo.manage2soar.com"] not in recipient_lists
    assert ["treas_only@example.com"] in recipient_lists
    assert ["tp_only@example.com"] in recipient_lists
    assert mock_send_mail.call_count == 2
    assert Notification.objects.filter(
        user=treasurer_towpilot, dismissed=False, message__contains="hydraulic leak"
    ).exists()
    assert Notification.objects.filter(
        user=other_towpilot, dismissed=False, message__contains="hydraulic leak"
    ).exists()
