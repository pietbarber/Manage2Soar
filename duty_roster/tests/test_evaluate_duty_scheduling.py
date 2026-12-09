import json
import random
from datetime import date
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command

from duty_roster.management.commands.evaluate_duty_scheduling import (
    _season_preference_metrics,
    build_chunks,
    calculate_metrics,
    season_window,
    summarize,
)
from duty_roster.management.commands.generate_duty_dataset import (
    Command as DatasetCommand,
)
from duty_roster.models import DutyAssignment
from members.models import Member


def test_season_preference_metrics_measure_mix_and_pairing():
    days = [date(2026, 3, 7), date(2026, 3, 14), date(2026, 3, 21)]
    schedule = [
        {"date": days[0], "slots": {"instructor": 1, "towpilot": 2}},
        {"date": days[1], "slots": {"instructor": 1, "towpilot": 2}},
        {"date": days[2], "slots": {"towpilot": 1}},
    ]
    member = SimpleNamespace(
        instructor=True, towpilot=True, duty_officer=False, assistant_duty_officer=False
    )
    pref = SimpleNamespace(instructor_percent=50, towpilot_percent=50)
    metrics = _season_preference_metrics(
        schedule, ["instructor", "towpilot"], {1: pref}, {1: member}, {(1, 2), (2, 1)}
    )
    assert metrics["pairing"]["alignment_rate"] == 100
    assert len(metrics["pairing"]["pairs"]) == 1
    assert metrics["role_mix"]["deviation_assignments"] == 0.5
    assert metrics["role_mix"]["deviation_rate"] == 16.67


def test_generated_role_preferences_are_normalized():
    generator = DatasetCommand()
    for seed in range(100):
        values = generator._roll_percentages(
            ["instructor", "towpilot", "duty_officer"], random.Random(seed)
        )
        assert sum(values.values()) == 100
        assert all(0 <= value <= 100 for value in values.values())


def test_season_quality_counts_weekends_across_chunk_boundaries():
    first, second = date(2026, 3, 7), date(2026, 3, 15)
    schedule = [
        {"date": first, "slots": {"instructor": 1}},
        {"date": second, "slots": {"instructor": 1}},
    ]
    pref = SimpleNamespace(preferred_day="sat", allow_weekend_double=False)
    chunks = [
        {
            "metrics": calculate_metrics([entry], ["instructor"], set(), set()),
            "solve_time_ms": 1,
        }
        for entry in schedule
    ]
    totals = summarize(chunks, schedule, ["instructor"], {1: pref}, {})["totals"]
    assert totals["adjacent_weekend_repeats"] == 1
    assert totals["min_rest_gap_days"] == 8
    assert totals["preferred_day_match_rate"] == 50


def test_season_window_and_two_month_chunks():
    start, end = season_window(2027)
    assert start == date(2027, 3, 1)
    assert end == date(2027, 12, 15)
    assert build_chunks(start, end, 2) == [
        (date(2027, 3, 1), date(2027, 4, 30)),
        (date(2027, 5, 1), date(2027, 6, 30)),
        (date(2027, 7, 1), date(2027, 8, 31)),
        (date(2027, 9, 1), date(2027, 10, 31)),
        (date(2027, 11, 1), date(2027, 12, 15)),
    ]


@pytest.mark.django_db
def test_pipeline_reports_all_chunks_and_discards_data_by_default(monkeypatch):
    def fake_generate_roster(*args, **kwargs):
        member = Member.objects.filter(username__startswith="dutydemo-").first()
        return [
            {
                "date": kwargs["start_date"],
                "slots": {"instructor": member.pk},
                "diagnostics": {},
            }
        ]

    monkeypatch.setattr(
        "duty_roster.management.commands.evaluate_duty_scheduling.generate_roster",
        fake_generate_roster,
    )
    stdout = StringIO()
    call_command(
        "evaluate_duty_scheduling",
        "--year",
        "2027",
        "--size",
        "small",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )
    report = json.loads(stdout.getvalue())

    assert len(report["chunks"]) == 5
    assert report["summary"]["totals"]["days"] == 5
    assert report["summary"]["totals"]["filled_slots"] == 5
    assert report["summary"]["per_role"]["instructor"]["filled"] == 5
    first_day = report["chunks"][0]["schedule"][0]
    assert first_day["date"] == "2027-03-01"
    assert first_day["slots"]["instructor"]["username"].startswith("dutydemo-")
    assert first_day["slots"]["towpilot"] is None
    assert DutyAssignment.objects.count() == 0
    assert not Member.objects.filter(username__startswith="dutydemo-").exists()


@pytest.mark.django_db
def test_pipeline_keeps_data_when_requested(monkeypatch):
    def fake_generate_roster(*args, **kwargs):
        return [{"date": kwargs["start_date"], "slots": {}, "diagnostics": {}}]

    monkeypatch.setattr(
        "duty_roster.management.commands.evaluate_duty_scheduling.generate_roster",
        fake_generate_roster,
    )
    stdout = StringIO()
    call_command(
        "evaluate_duty_scheduling",
        "--year",
        "2027",
        "--size",
        "small",
        "--keep-data",
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )
    report = json.loads(stdout.getvalue())

    assert report["keep_data"] is True
    assert DutyAssignment.objects.count() == 5
    assert Member.objects.filter(username__startswith="dutydemo-").count() == 40
