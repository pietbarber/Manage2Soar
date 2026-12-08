from unittest.mock import Mock

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from logsheet import views
from logsheet.forms import get_towplane_closeout_choices
from logsheet.models import MaintenanceIssue, Towplane


def _direct_request(method, path, user, data=None):
    """Build a request suitable for calling a decorated view directly."""
    factory = RequestFactory()
    request = getattr(factory, method.lower())(path, data or {})
    SessionMiddleware(lambda request: None).process_request(request)
    request.session.save()
    request.user = user
    request._messages = Mock()
    return request


@pytest.mark.django_db
def test_manage_logsheet_finances_view_accessible(client, active_member, logsheet):
    client.force_login(active_member)
    response = client.get(
        reverse("logsheet:manage_logsheet_finances", args=[logsheet.pk])
    )
    assert response.status_code == 200
    assert "flight_data" in response.context


@pytest.mark.django_db
def test_edit_logsheet_closeout_view(client, active_member, logsheet):
    client.force_login(active_member)
    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )
    assert response.status_code == 200
    assert "form" in response.context
    # Issue #411: Verify tow_pilots_data is in context
    assert "tow_pilots_data" in response.context
    # Should be a dict (empty if no flights with tow pilots)
    assert isinstance(response.context["tow_pilots_data"], dict)


@pytest.mark.django_db
def test_towplane_closeout_choices_use_one_query(active_member):
    towplanes = [
        Towplane.objects.create(
            name=f"Towplane {index}", n_number=f"N{index:03d}", club_owned=True
        )
        for index in range(4)
    ]
    MaintenanceIssue.objects.create(
        towplane=towplanes[0],
        reported_by=active_member,
        description="Grounded for maintenance",
        grounded=True,
    )

    with CaptureQueriesContext(connection) as queries:
        choices = get_towplane_closeout_choices()

    assert len(queries) == 1
    eligible_ids = {choice_id for _, options in choices for choice_id, _ in options}
    assert towplanes[0].pk not in eligible_ids
    assert {tp.pk for tp in towplanes[1:]} <= eligible_ids


@pytest.mark.django_db
def test_edit_logsheet_closeout_tow_pilot_summary(
    client, active_member, logsheet, member_towpilot, towplane, glider
):
    """Issue #411: Test tow pilot summary data structure and aggregation"""
    from datetime import time

    from logsheet.models import Flight

    client.force_login(active_member)

    # Create flights with same pilot, same towplane - should aggregate
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane,
        release_altitude=2000,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane,
        release_altitude=3000,
        launch_time=time(12, 0),
        landing_time=time(13, 0),
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )

    tow_pilots_data = response.context["tow_pilots_data"]
    assert len(tow_pilots_data) == 1

    # Get the pilot's data (dict keys are pilot names)
    pilot_data = list(tow_pilots_data.values())[0]

    # Verify structure
    assert "towplanes" in pilot_data
    assert "total_tows" in pilot_data
    assert "total_feet" in pilot_data

    # Verify aggregation: 2 tows, 5000 total feet
    assert pilot_data["total_tows"] == 2
    assert pilot_data["total_feet"] == 5000

    # Verify towplane breakdown
    assert len(pilot_data["towplanes"]) == 1
    assert pilot_data["towplanes"][0]["tow_count"] == 2
    assert pilot_data["towplanes"][0]["total_feet"] == 5000

    # Verify template renders without errors
    assert b"Tow Pilot Summary" in response.content
    assert b"Towpilot Jones" in response.content
    assert b"Total" in response.content


@pytest.mark.django_db
def test_edit_logsheet_closeout_tow_pilot_multiple_towplanes(
    client, active_member, logsheet, member_towpilot, glider
):
    """Issue #411: Test tow pilot with multiple towplanes - verify grouping"""
    from datetime import time

    from logsheet.models import Flight, Towplane

    client.force_login(active_member)

    # Create two different towplanes
    towplane1 = Towplane.objects.create(n_number="N123AB", make="Piper", model="Pawnee")
    towplane2 = Towplane.objects.create(n_number="N456CD", make="Cessna", model="L-19")

    # Same pilot, different towplanes
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane1,
        release_altitude=2000,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane2,
        release_altitude=3000,
        launch_time=time(12, 0),
        landing_time=time(13, 0),
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )

    tow_pilots_data = response.context["tow_pilots_data"]
    assert len(tow_pilots_data) == 1

    pilot_data = list(tow_pilots_data.values())[0]
    assert pilot_data["total_tows"] == 2
    assert pilot_data["total_feet"] == 5000

    # Should have 2 towplane entries
    assert len(pilot_data["towplanes"]) == 2
    towplane_n_numbers = {tp["n_number"] for tp in pilot_data["towplanes"]}
    assert "N123AB" in towplane_n_numbers
    assert "N456CD" in towplane_n_numbers

    # Verify template renders without errors
    assert b"Tow Pilot Summary" in response.content
    assert b"Towpilot Jones" in response.content
    assert b"N123AB" in response.content
    assert b"N456CD" in response.content


@pytest.mark.django_db
def test_edit_logsheet_closeout_tow_pilot_null_release_altitude(
    client, active_member, logsheet, member_towpilot, towplane, glider
):
    """Issue #411: Test NULL release_altitude - verify Sum handles nulls correctly"""
    from datetime import time

    from logsheet.models import Flight

    client.force_login(active_member)

    # Flight with null release_altitude
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane,
        release_altitude=None,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
    )
    # Flight with valid release_altitude
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=member_towpilot,
        towplane=towplane,
        release_altitude=2000,
        launch_time=time(12, 0),
        landing_time=time(13, 0),
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )

    tow_pilots_data = response.context["tow_pilots_data"]
    pilot_data = list(tow_pilots_data.values())[0]

    # Should count both tows, total_feet should handle NULL correctly (0 + 2000)
    assert pilot_data["total_tows"] == 2
    assert pilot_data["total_feet"] == 2000

    # Verify template renders without errors
    assert b"Tow Pilot Summary" in response.content
    assert b"Towpilot Jones" in response.content


@pytest.mark.django_db
def test_edit_logsheet_closeout_tow_pilot_empty_names(
    client, active_member, logsheet, towplane, glider
):
    """Issue #411: Test pilots with empty names - verify unique keys and fallback"""
    from datetime import time

    from logsheet.models import Flight
    from members.models import Member

    client.force_login(active_member)

    # Create two pilots with empty names (different IDs)
    pilot1 = Member.objects.create(username="pilot1", first_name="", last_name="")
    pilot2 = Member.objects.create(username="pilot2", first_name="", last_name="")

    # Create flights with different unnamed pilots
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=pilot1,
        towplane=towplane,
        release_altitude=2000,
        launch_time=time(10, 0),
        landing_time=time(11, 0),
    )
    Flight.objects.create(
        logsheet=logsheet,
        pilot=active_member,
        glider=glider,
        tow_pilot=pilot2,
        towplane=towplane,
        release_altitude=3000,
        launch_time=time(12, 0),
        landing_time=time(13, 0),
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )

    tow_pilots_data = response.context["tow_pilots_data"]

    # Should have 2 separate entries (not grouped together)
    assert len(tow_pilots_data) == 2

    # Both should be named "Unknown Pilot"
    for pilot_data in tow_pilots_data.values():
        assert pilot_data["name"] == "Unknown Pilot"
        assert pilot_data["total_tows"] == 1

    # Verify template renders without errors and shows "Unknown Pilot"
    assert b"Tow Pilot Summary" in response.content
    assert b"Unknown Pilot" in response.content
    assert b"Unknown Pilot Total" in response.content


@pytest.mark.django_db
def test_view_logsheet_closeout_view(client, active_member, logsheet):
    client.force_login(active_member)
    response = client.get(
        reverse("logsheet:view_logsheet_closeout", args=[logsheet.pk])
    )
    assert response.status_code == 200
    assert "maintenance_issues" in response.context


@pytest.mark.django_db
def test_add_maintenance_issue_success(client, active_member, glider, logsheet):
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {
            "description": "Flat tire",
            "glider": glider.pk,
        },
    )
    assert response.status_code == 302
    assert MaintenanceIssue.objects.filter(description="Flat tire").exists()


@pytest.mark.django_db
def test_add_maintenance_issue_redirects_to_same_origin_referer(
    client, active_member, glider, logsheet
):
    """Issue #1155: return to the page the issue was submitted from."""
    referer = f"http://testserver{reverse('logsheet:manage', args=[logsheet.pk])}"
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Nose wheel shimmy", "glider": glider.pk},
        HTTP_REFERER=referer,
    )
    assert response.status_code == 302
    assert response.url == reverse("logsheet:manage", args=[logsheet.pk])
    assert MaintenanceIssue.objects.filter(description="Nose wheel shimmy").exists()


@pytest.mark.django_db
def test_add_maintenance_issue_falls_back_to_manage_page(
    client, active_member, glider, logsheet
):
    """Issue #1155: without a referer, redirect to the manage page, not the
    closeout page (which 403s for non-privileged members)."""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Aileron tab loose", "glider": glider.pk},
    )
    assert response.status_code == 302
    assert response.url == reverse("logsheet:manage", args=[logsheet.pk])


@pytest.mark.django_db
def test_add_maintenance_issue_ignores_cross_origin_referer(
    client, active_member, glider, logsheet
):
    """Issue #1155: a cross-origin referer is never used as the redirect target."""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Tail wheel pressure low", "glider": glider.pk},
        HTTP_REFERER="https://evil.example.com/phish",
    )
    assert response.status_code == 302
    assert response.url == reverse("logsheet:manage", args=[logsheet.pk])


@pytest.mark.django_db
def test_add_maintenance_issue_ignores_unknown_same_origin_referer(
    client, active_member, glider, logsheet
):
    """Issue #1155: only the two known logsheet pages are valid redirect
    targets; any other same-origin path falls back to the manage page."""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Wing crack", "glider": glider.pk},
        HTTP_REFERER=f"http://testserver/some/other/page",
    )
    assert response.status_code == 302
    assert response.url == reverse("logsheet:manage", args=[logsheet.pk])


@pytest.mark.django_db
def test_add_maintenance_issue_redirects_to_closeout_referer(
    client, active_member, glider, logsheet
):
    """Issue #1155: submitting from the closeout page keeps the user there
    (preserves the pre-#1155 behavior for members with closeout access)."""
    referer = f"http://testserver{reverse('logsheet:edit_logsheet_closeout', args=[logsheet.pk])}"
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Oil pressure drop", "glider": glider.pk},
        HTTP_REFERER=referer,
    )
    assert response.status_code == 302
    assert response.url == reverse(
        "logsheet:edit_logsheet_closeout", args=[logsheet.pk]
    )


@pytest.mark.django_db
def test_manage_view_shows_closeout_summary(client, active_member, logsheet, towplane):
    """Issue #1155: the main logsheet view surfaces towplane closeout notes,
    maintenance issues, and an inline Add Maintenance Issue modal."""
    from logsheet.models import TowplaneCloseout

    towplane.name = "Club C-172"
    towplane.save()
    TowplaneCloseout.objects.create(
        logsheet=logsheet,
        towplane=towplane,
        notes="<p>Oil top-off done. Brake wear noted.</p>",
    )
    MaintenanceIssue.objects.create(
        logsheet=logsheet,
        towplane=towplane,
        reported_by=active_member,
        description="Brake pedal soft",
        grounded=False,
    )

    client.force_login(active_member)
    response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    # AC#4: closeout notes visible on the main view
    assert "Oil top-off done." in content
    # AC#4: maintenance issues visible on the main view
    assert "Brake pedal soft" in content
    # AC#2: inline Add Maintenance Issue modal wired to the create endpoint
    assert 'id="manageAddIssueModal"' in content
    assert reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]) in content


@pytest.mark.django_db
def test_manage_view_sanitizes_malicious_closeout_notes(
    client, active_member, logsheet, towplane
):
    """Issue #1155 code review (stored XSS): towplane closeout notes are
    sanitized before rendering, including notes stored before the fix."""
    from logsheet.models import TowplaneCloseout

    towplane.name = "Club C-172"
    towplane.save()
    TowplaneCloseout.objects.create(
        logsheet=logsheet,
        towplane=towplane,
        notes=(
            "<p>Oil top-off done.</p>"
            "<script>XSS_SCRIPT_PAYLOAD</script>"
            '<img src=x onerror="XSS_ONERROR_PAYLOAD">'
            '<a href="javascript:XSS_JS_URL">click</a>'
        ),
    )

    client.force_login(active_member)
    response = client.get(reverse("logsheet:manage", args=[logsheet.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    # Benign note text survives sanitization
    assert "Oil top-off done." in content
    # None of the executable payloads is rendered
    assert "<script>XSS_SCRIPT_PAYLOAD</script>" not in content
    assert "XSS_ONERROR_PAYLOAD" not in content
    assert "javascript:XSS_JS_URL" not in content


@pytest.mark.django_db
def test_add_maintenance_issue_ajax_success(client, active_member, glider, logsheet):
    """Test AJAX submission of maintenance issue returns JSON response"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Flat tire on main gear", "glider": glider.pk},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert "issue" in data
    assert data["issue"]["description"] == "Flat tire on main gear"
    assert data["issue"]["glider"] == str(glider)
    assert MaintenanceIssue.objects.filter(
        description="Flat tire on main gear"
    ).exists()


@pytest.mark.django_db
def test_add_maintenance_issue_ajax_validation_error(client, active_member, logsheet):
    """Test AJAX submission with missing aircraft returns error"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {"description": "Issue without aircraft"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert response.status_code == 400
    data = response.json()
    assert data["success"] is False
    assert "error" in data
    assert "errors" in data  # Should include detailed form errors


@pytest.mark.django_db
def test_add_maintenance_issue_ajax_grounded_flag(
    client, active_member, towplane, logsheet
):
    """Test AJAX submission with grounded flag"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue", args=[logsheet.pk]),
        {
            "description": "Engine failure",
            "towplane": towplane.pk,
            "grounded": True,
        },
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["issue"]["grounded"] is True
    issue = MaintenanceIssue.objects.get(description="Engine failure")
    assert issue.grounded is True


@pytest.mark.django_db
def test_equipment_list_view(client, active_member):
    client.force_login(active_member)
    response = client.get(reverse("logsheet:equipment_list"))
    assert response.status_code == 200
    assert "gliders" in response.context


@pytest.mark.django_db
def test_maintenance_issues_view(client, active_member):
    client.force_login(active_member)
    response = client.get(reverse("logsheet:maintenance_issues"))
    assert response.status_code == 200
    assert "open_issues" in response.context


@pytest.mark.django_db
def test_mark_issue_resolved_authorized(client, meister_member, maintenance_issue):
    client.force_login(meister_member)
    response = client.post(
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        {"resolution_notes": "Fixed brake inspection issue."},
    )
    assert response.status_code == 200
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is True


@pytest.mark.django_db
def test_maintenance_mark_resolved_forbidden_for_unassigned_member(
    client, active_member, maintenance_issue
):
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        {"resolution_notes": "Attempted unauthorized resolution."},
    )

    assert response.status_code == 403
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is False
    assert maintenance_issue.resolved_by is None


@pytest.mark.django_db
def test_mark_issue_resolved_directly_rejects_unassigned_member(
    active_member, maintenance_issue
):
    request = _direct_request(
        "POST",
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        active_member,
    )

    response = views.mark_issue_resolved(request, maintenance_issue.pk)

    assert response.status_code == 302
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is False


@pytest.mark.django_db
def test_resolve_maintenance_issue_directly_rejects_unassigned_member(
    active_member, maintenance_issue
):
    request = _direct_request(
        "POST",
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        active_member,
        {"notes": "Attempted unauthorized resolution."},
    )

    response = views.resolve_maintenance_issue(request, maintenance_issue.pk)

    assert response.status_code == 403
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is False


@pytest.mark.django_db
def test_mark_issue_resolved_rejects_get(active_member, maintenance_issue):
    request = _direct_request(
        "GET",
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        active_member,
    )

    response = views.mark_issue_resolved(request, maintenance_issue.pk)

    assert response.status_code == 405
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is False


@pytest.mark.django_db
def test_resolve_maintenance_issue_post(client, meister_member, maintenance_issue):
    client.force_login(meister_member)
    response = client.post(
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        {"resolution_notes": "Fixed valve."},
    )
    assert response.status_code == 200
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is True


@pytest.mark.django_db
def test_maintenance_mark_resolved_requires_notes(
    client, meister_member, maintenance_issue
):
    client.force_login(meister_member)
    response = client.post(
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        {"resolution_notes": ""},
    )
    assert response.status_code == 400


@pytest.mark.django_db
def test_maintenance_mark_resolved_success(client, meister_member, maintenance_issue):
    client.force_login(meister_member)
    response = client.post(
        reverse("logsheet:maintenance_mark_resolved", args=[maintenance_issue.pk]),
        {"resolution_notes": "Patched leak."},
    )
    assert response.status_code == 200
    maintenance_issue.refresh_from_db()
    assert maintenance_issue.resolved is True


@pytest.mark.django_db
def test_maintenance_deadlines_view(client, active_member):
    client.force_login(active_member)
    response = client.get(reverse("logsheet:maintenance_deadlines"))
    assert response.status_code == 200
    assert "deadlines" in response.context


# =============================================================================
# Tests for standalone add maintenance issue (Issue #553)
# =============================================================================


@pytest.mark.django_db
def test_add_maintenance_issue_standalone_success(client, active_member, glider):
    """Test standalone maintenance issue submission without logsheet"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue_standalone"),
        {
            "description": "Canopy latch needs adjustment",
            "glider": glider.pk,
        },
    )
    # Should redirect to maintenance issues page
    assert response.status_code == 302
    assert response.url == reverse("logsheet:maintenance_issues")

    # Verify issue was created
    issue = MaintenanceIssue.objects.get(description="Canopy latch needs adjustment")
    assert issue.glider == glider
    assert issue.reported_by == active_member
    assert issue.logsheet is None  # No logsheet association


@pytest.mark.django_db
def test_add_maintenance_issue_standalone_with_towplane(
    client, active_member, towplane
):
    """Test standalone maintenance issue for towplane"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue_standalone"),
        {
            "description": "Engine running rough",
            "towplane": towplane.pk,
            "grounded": "on",
        },
    )
    assert response.status_code == 302

    issue = MaintenanceIssue.objects.get(description="Engine running rough")
    assert issue.towplane == towplane
    assert issue.grounded is True


@pytest.mark.django_db
def test_add_maintenance_issue_standalone_validation_error(client, active_member):
    """Test standalone submission with missing aircraft shows error"""
    client.force_login(active_member)
    response = client.post(
        reverse("logsheet:add_maintenance_issue_standalone"),
        {"description": "Issue without aircraft"},
    )
    # Should redirect back with error message
    assert response.status_code == 302
    assert response.url == reverse("logsheet:maintenance_issues")
    # Issue should NOT be created
    assert not MaintenanceIssue.objects.filter(
        description="Issue without aircraft"
    ).exists()


@pytest.mark.django_db
def test_add_maintenance_issue_standalone_requires_post(client, active_member):
    """Test standalone endpoint only accepts POST"""
    client.force_login(active_member)
    response = client.get(reverse("logsheet:add_maintenance_issue_standalone"))
    assert response.status_code == 405  # Method not allowed


@pytest.mark.django_db
def test_add_maintenance_issue_standalone_requires_login(client, glider):
    """Test standalone endpoint requires authentication"""
    response = client.post(
        reverse("logsheet:add_maintenance_issue_standalone"),
        {
            "description": "Test issue",
            "glider": glider.pk,
        },
    )
    # Should redirect to login
    assert response.status_code == 302
    assert "/login/" in response.url or "/accounts/login/" in response.url


@pytest.mark.django_db
def test_maintenance_issues_view_includes_aircraft_for_modal(client, active_member):
    """Test maintenance issues view passes gliders and towplanes for Add Issue modal"""
    client.force_login(active_member)
    response = client.get(reverse("logsheet:maintenance_issues"))
    assert response.status_code == 200
    # Issue #553: View should include aircraft for the Add Issue modal
    assert "gliders" in response.context
    assert "towplanes" in response.context


@pytest.mark.django_db
def test_edit_logsheet_closeout_virtual_towplane_handling(
    client, active_member, logsheet
):
    """Test that edit_logsheet_closeout correctly handles virtual towplanes for Issue #623"""
    from datetime import date, time

    from logsheet.models import Flight, Glider, Logsheet, Towplane, TowplaneCloseout

    # Create virtual towplanes
    winch = Towplane.objects.create(n_number="WINCH", name="Winch", is_active=True)
    other = Towplane.objects.create(n_number="OTHER", name="Other", is_active=True)
    self_tp = Towplane.objects.create(n_number="SELF", name="Self", is_active=True)

    # Create club-owned and private gliders
    club_glider = Glider.objects.create(
        n_number="001",
        make="ASK21",
        model="Club Glider",
        club_owned=True,
        is_active=True,
    )
    private_glider = Glider.objects.create(
        n_number="002",
        make="ASW20",
        model="Private Glider",
        club_owned=False,
        is_active=True,
    )

    # Test 1: WINCH flight - no closeout should be created
    Flight.objects.create(
        logsheet=logsheet,
        glider=club_glider,
        towplane=winch,
        pilot=active_member,
        landing_time=time(12, 0),
        launch_time=time(12, 0),
        release_altitude=0,
    )

    client.force_login(active_member)
    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )
    assert response.status_code == 200

    # WINCH should not have a closeout created
    assert not TowplaneCloseout.objects.filter(
        logsheet=logsheet, towplane=winch
    ).exists()

    # Test 2: OTHER flight - no closeout should be created
    Flight.objects.create(
        logsheet=logsheet,
        glider=club_glider,
        towplane=other,
        pilot=active_member,
        landing_time=time(12, 0),
        launch_time=time(12, 0),
        release_altitude=0,
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )
    assert response.status_code == 200

    # OTHER should not have a closeout created
    assert not TowplaneCloseout.objects.filter(
        logsheet=logsheet, towplane=other
    ).exists()

    # Test 3: SELF with club-owned glider - closeout SHOULD be created (Hobbs tracking)
    Flight.objects.create(
        logsheet=logsheet,
        glider=club_glider,
        towplane=self_tp,
        pilot=active_member,
        landing_time=time(12, 0),
        launch_time=time(12, 0),
        release_altitude=0,
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet.pk])
    )
    assert response.status_code == 200

    # SELF with club glider SHOULD have a closeout created
    assert TowplaneCloseout.objects.filter(logsheet=logsheet, towplane=self_tp).exists()

    # Test 4: SELF with privately-owned glider - no closeout should be created
    logsheet2 = Logsheet.objects.create(
        log_date=date(2024, 1, 2), airfield=logsheet.airfield, created_by=active_member
    )
    Flight.objects.create(
        logsheet=logsheet2,
        glider=private_glider,
        towplane=self_tp,
        pilot=active_member,
        landing_time=time(12, 0),
        launch_time=time(12, 0),
        release_altitude=0,
    )

    response = client.get(
        reverse("logsheet:edit_logsheet_closeout", args=[logsheet2.pk])
    )
    assert response.status_code == 200

    # SELF with private glider should NOT have a closeout created
    assert not TowplaneCloseout.objects.filter(
        logsheet=logsheet2, towplane=self_tp
    ).exists()
