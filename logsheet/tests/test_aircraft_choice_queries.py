import pytest
from django.db import connection
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from logsheet.forms import FlightForm, get_towplane_closeout_choices
from logsheet.models import Glider, MaintenanceIssue, Towplane
from logsheet.utils.aircraft import get_available_gliders
from logsheet.views import equipment_list
from siteconfig.models import SiteConfiguration


@pytest.mark.django_db
def test_aircraft_choices_batch_grounding_and_preserve_eligibility(
    active_member, django_assert_num_queries
):
    SiteConfiguration.objects.create(
        club_name="Test", domain_name="test.example.com", club_abbreviation="TST"
    )
    gliders = [
        Glider.objects.create(n_number=f"NQ{i}", is_active=(i != 3)) for i in range(4)
    ]
    towplanes = [
        Towplane.objects.create(n_number=f"NT{i}", name=f"Tug {i}", club_owned=(i < 2))
        for i in range(4)
    ]
    towplanes[3].is_active = False
    towplanes[3].save()
    for aircraft in (gliders[0], towplanes[0]):
        field = "glider" if isinstance(aircraft, Glider) else "towplane"
        MaintenanceIssue.objects.create(
            **{field: aircraft},
            grounded=True,
            reported_by=active_member,
            description="Unresolved grounding",
        )
    MaintenanceIssue.objects.create(glider=gliders[1], grounded=True, resolved=True)
    MaintenanceIssue.objects.create(glider=gliders[2], grounded=False)
    with django_assert_num_queries(1):
        available = list(get_available_gliders())
    assert {g.pk for g in available} == {g.pk for g in gliders[1:]}
    with django_assert_num_queries(1):
        choices = get_towplane_closeout_choices()
    assert choices == [
        ("Club towplanes", [(towplanes[1].pk, str(towplanes[1]))]),
        ("Other", [(towplanes[2].pk, str(towplanes[2]))]),
    ]
    for shared_gliders in (available, []):
        with CaptureQueriesContext(connection) as queries:
            form = FlightForm(available_gliders=shared_gliders)
        assert not any('FROM "logsheet_glider"' in q["sql"] for q in queries)
        assert {pk for pk, _ in form.fields["glider"].choices} == {
            g.pk for g in shared_gliders
        }


@pytest.mark.django_db
def test_equipment_render_uses_batched_grounding(active_member):
    gliders = [Glider.objects.create(n_number=f"NE{i}") for i in range(4)]
    Towplane.objects.create(n_number="NET", name="Tug", club_owned=True)
    MaintenanceIssue.objects.create(glider=gliders[0], grounded=True)
    request = RequestFactory().get("/equipment/")
    request.user = active_member
    request.session = {}
    with CaptureQueriesContext(connection) as queries:
        response = equipment_list.__wrapped__(request)
    assert response.status_code == 200
    assert b"Grounded" in response.content
    assert b"Available" in response.content
    maintenance_reads = [
        q for q in queries if '"logsheet_maintenanceissue"' in q["sql"]
    ]
    assert len(maintenance_reads) == 2
