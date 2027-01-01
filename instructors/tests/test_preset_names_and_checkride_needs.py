"""Written-test presets with mixed-case names, and the checkride page's two
experience tables (issue #1280, items 3 and 5)."""

import re
from datetime import date, time

import pytest
from django.urls import reverse

from knowledgetest.models import Question, QuestionCategory, TestPreset
from logsheet.models import Airfield, Flight, Glider, Logsheet
from members.models import Member
from siteconfig.models import MembershipStatus


@pytest.fixture
def instructor(db):
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    user = Member.objects.create_user(
        username="preset-instructor",
        membership_status="Full Member",
        instructor=True,
    )
    user._sync_groups()
    return user


# ---------------------------------------------------------------------------
# Item 3: a preset is found by the name the page links it by
# ---------------------------------------------------------------------------


@pytest.fixture
def presets(db):
    TestPreset.objects.all().delete()
    category, _ = QuestionCategory.objects.get_or_create(
        code="GF", defaults={"description": "Ground Fundamentals"}
    )
    # A preset weight is capped at the number of questions available.
    for number in range(9):
        Question.objects.create(
            qnum=9200 + number,
            category=category,
            question_text=f"Question {number}?",
            option_a="A",
            option_b="B",
            option_c="C",
            option_d="D",
            correct_answer="A",
        )
    TestPreset.objects.create(name="ASK21", category_weights={"GF": 3})
    TestPreset.objects.create(name="Duty Officer", category_weights={"GF": 7})


def _weight(client, preset):
    response = client.get(
        reverse("instructors:create-written-test"), {"preset": preset}
    )
    assert response.status_code == 200
    return response.context["form"].fields["weight_GF"].initial


@pytest.mark.parametrize(
    "requested,expected",
    [
        ("ASK21", 3),
        ("Duty Officer", 7),
        # The old lookup upper-cased the name, so ?preset=ask21 worked; a
        # name in another case still finds its preset.
        ("ask21", 3),
        ("duty officer", 7),
        ("No Such Preset", 0),
    ],
)
def test_preset_prefills_by_its_stored_name(
    client, instructor, presets, requested, expected
):
    client.force_login(instructor)

    assert _weight(client, requested) == expected


def test_the_page_links_a_preset_whose_name_needs_url_encoding(
    client, instructor, presets
):
    """Following the page's own link must find the preset."""
    TestPreset.objects.create(name="Rules & Regs #2 + more", category_weights={"GF": 5})
    client.force_login(instructor)
    url = reverse("instructors:create-written-test")
    html = client.get(url).content.decode()

    hrefs = re.findall(r'href="(\?preset=[^"]*)"', html)
    assert len(hrefs) == 3
    weights = sorted(
        client.get(url + href.replace("&amp;", "&"))
        .context["form"]
        .fields["weight_GF"]
        .initial
        for href in hrefs
    )

    assert weights == [3, 5, 7]


def test_exact_name_wins_over_another_case(client, instructor, presets):
    TestPreset.objects.create(name="ask21", category_weights={"GF": 9})
    client.force_login(instructor)

    assert _weight(client, "ask21") == 9
    assert _weight(client, "ASK21") == 3


# ---------------------------------------------------------------------------
# Item 5: each experience table shows its own requirements
# ---------------------------------------------------------------------------


def _needs(html, label):
    """The Needs cell of every row with this label, in page order."""
    return [
        cell.strip()
        for cell in re.findall(re.escape(label) + r"</td>\s*<td>(.*?)</td>", html, re.S)
    ]


def _checkride_page(client, hours_per_flight, flights):
    student = Member.objects.create_user(
        username=f"checkride-student-{flights}", membership_status="Full Member"
    )
    MembershipStatus.objects.get_or_create(
        name="Full Member", defaults={"is_active": True}
    )
    airfield, _ = Airfield.objects.get_or_create(
        identifier="KFRR", defaults={"name": "Front Royal"}
    )
    glider, _ = Glider.objects.get_or_create(
        n_number="N1280B", defaults={"club_owned": True}
    )
    for i in range(flights):
        logsheet = Logsheet.objects.create(
            log_date=date(2026, 1, 1 + i), airfield=airfield, created_by=student
        )
        Flight.objects.create(
            logsheet=logsheet,
            pilot=student,
            glider=glider,
            launch_time=time(8, 0),
            landing_time=time(8 + hours_per_flight, 0),
        )
    client.force_login(student)
    response = client.get(
        reverse("instructors:needed_for_checkride", args=[student.pk])
    )
    assert response.status_code == 200
    return response


@pytest.mark.django_db
@pytest.mark.parametrize(
    "hours_per_flight,flights",
    [
        pytest.param(2, 2, id="4-club-glider-hours"),
        pytest.param(10, 4, id="40-club-glider-hours"),
    ],
)
def test_each_table_shows_the_requirements_of_its_own_paragraph(
    client, hours_per_flight, flights
):
    html = _checkride_page(client, hours_per_flight, flights).content.decode()

    # Paragraph (1) asks for 10 hours, paragraph (2) for 3.
    assert _needs(html, "Total Glider Flight Time (h)") == ["10", "3"]
    # Both ask for 10 solo flights and 3 recent training flights.
    assert _needs(html, "Solo Launches/Landings") == ["10"]
    assert _needs(html, "Solo Flights") == ["10"]
    assert len(re.findall(r"Training Flights Since [^<]*</td>\s*<td>3</td>", html)) == 2
    # Only paragraph (1) asks for 20 flights and 2 solo hours.
    assert _needs(html, "Total Glider Flights") == ["20"]
    assert _needs(html, "Solo Flight Time (h)") == ["2"]
