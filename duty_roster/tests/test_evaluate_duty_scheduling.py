import json
import random
from datetime import date
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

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
from siteconfig.models import SiteConfiguration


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
def test_pipeline_rejects_active_members_outside_synthetic_prefix():
    # The schedulers pool every active member, but _persist() discards IDs
    # outside the synthetic namespace, so those assignments would vanish and
    # later chunks would lose the workload history. The command must reject
    # such databases before configuring or generating data.
    config = SiteConfiguration.objects.create(
        club_name="Test Club",
        club_abbreviation="TST",
        domain_name="example.com",
    )
    # Member.save() syncs is_active with membership status, so an explicitly
    # active member needs an active status or it is flipped back to inactive.
    Member.objects.create(
        username="real-pilot",
        first_name="Real",
        last_name="Pilot",
        email="real-pilot@example.invalid",
        membership_status="Full Member",
        is_active=True,
    )

    with pytest.raises(
        CommandError, match="outside the 'dutydemo-' synthetic namespace"
    ):
        call_command(
            "evaluate_duty_scheduling",
            "--year",
            "2027",
            "--size",
            "small",
            "--json",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    # Rejected before any data was generated or configuration changed.
    assert not Member.objects.filter(username__startswith="dutydemo-").exists()
    config.refresh_from_db()
    assert config.operations_start_period == "First weekend of May"
    assert config.operations_end_period == "Last weekend of October"


@pytest.mark.django_db
def test_pipeline_allows_inactive_members_outside_synthetic_prefix(monkeypatch):
    # Only active members enter the schedulers' pool, so an inactive foreign
    # member must not trip the rejection. Active membership plus explicit
    # deactivation: Member.save() keeps is_active False.
    Member.objects.create(
        username="former-pilot",
        first_name="Former",
        last_name="Pilot",
        email="former-pilot@example.invalid",
        membership_status="Full Member",
        is_active=False,
    )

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
        "--json",
        stdout=stdout,
        stderr=StringIO(),
    )
    report = json.loads(stdout.getvalue())
    assert len(report["chunks"]) == 5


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


class _FakeAvatarStorage:
    """Stand-in for default_storage that records deletions instead of doing I/O."""

    def __init__(self):
        self.deleted = []

    def exists(self, name):
        return False

    def delete(self, name):
        self.deleted.append(name)


def _install_avatar_fakes(monkeypatch, storage, generated):
    monkeypatch.setattr("django.core.files.storage.default_storage", storage)
    monkeypatch.setattr(
        "members.models.generate_identicon",
        lambda username, path: generated.append((username, path)),
    )


@pytest.mark.django_db
@override_settings(TESTING=False)
def test_pipeline_deletes_generated_avatars_when_discarding_data(monkeypatch):
    # Member.save() writes identicon PNGs through default_storage outside
    # test mode; the rollback discards the synthetic rows but not the files,
    # so the command must delete the avatars this run created.
    storage = _FakeAvatarStorage()
    generated = []
    _install_avatar_fakes(monkeypatch, storage, generated)

    def fake_generate_roster(*args, **kwargs):
        return [{"date": kwargs["start_date"], "slots": {}, "diagnostics": {}}]

    monkeypatch.setattr(
        "duty_roster.management.commands.evaluate_duty_scheduling.generate_roster",
        fake_generate_roster,
    )
    call_command(
        "evaluate_duty_scheduling",
        "--year",
        "2027",
        "--size",
        "small",
        "--json",
        stdout=StringIO(),
        stderr=StringIO(),
    )

    assert generated, "dataset members should have triggered avatar creation"
    assert all(
        path.startswith("generated_avatars/by-member-id/profile_")
        for _, path in generated
    )
    assert set(storage.deleted) == {path for _, path in generated}
    assert not Member.objects.filter(username__startswith="dutydemo-").exists()


@pytest.mark.django_db
@override_settings(TESTING=False)
def test_pipeline_deletes_generated_avatars_when_scheduling_fails(monkeypatch):
    # The failure path must clean up avatar files while the synthetic rows
    # are still readable, before the rollback hides their paths.
    storage = _FakeAvatarStorage()
    generated = []
    _install_avatar_fakes(monkeypatch, storage, generated)

    def failing_generate_roster(*args, **kwargs):
        raise RuntimeError("solver exploded")

    monkeypatch.setattr(
        "duty_roster.management.commands.evaluate_duty_scheduling.generate_roster",
        failing_generate_roster,
    )
    with pytest.raises(RuntimeError, match="solver exploded"):
        call_command(
            "evaluate_duty_scheduling",
            "--year",
            "2027",
            "--size",
            "small",
            "--json",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    assert generated
    assert set(storage.deleted) == {path for _, path in generated}
    assert not Member.objects.filter(username__startswith="dutydemo-").exists()


@pytest.mark.django_db
@override_settings(TESTING=False)
def test_pipeline_keeps_generated_avatars_when_data_is_kept(monkeypatch):
    storage = _FakeAvatarStorage()
    generated = []
    _install_avatar_fakes(monkeypatch, storage, generated)

    def fake_generate_roster(*args, **kwargs):
        return [{"date": kwargs["start_date"], "slots": {}, "diagnostics": {}}]

    monkeypatch.setattr(
        "duty_roster.management.commands.evaluate_duty_scheduling.generate_roster",
        fake_generate_roster,
    )
    call_command(
        "evaluate_duty_scheduling",
        "--year",
        "2027",
        "--size",
        "small",
        "--keep-data",
        "--json",
        stdout=StringIO(),
        stderr=StringIO(),
    )

    assert generated
    kept = set(
        Member.objects.filter(username__startswith="dutydemo-").values_list(
            "profile_photo", flat=True
        )
    )
    assert kept and kept <= {path for _, path in generated}
    assert storage.deleted == []


@pytest.mark.django_db
@override_settings(TESTING=False)
def test_rejection_preserves_avatars_of_preexisting_prefix_members(monkeypatch):
    # A rejected run must not delete avatar files of prefix members that
    # existed before the run, because their rows survive the rollback.
    storage = _FakeAvatarStorage()
    generated = []
    _install_avatar_fakes(monkeypatch, storage, generated)
    Member.objects.create(
        username="dutydemo-old",
        email="dutydemo-old@example.com",
        membership_status="Full Member",
        profile_photo="generated_avatars/by-member-id/profile_999.png",
    )
    Member.objects.create(
        username="real-pilot",
        email="real-pilot@example.com",
        membership_status="Full Member",
    )
    # Setup above already generated real-pilot's avatar; only count what the
    # rejected run itself does.
    setup_generated = len(generated)

    with pytest.raises(
        CommandError, match="outside the 'dutydemo-' synthetic namespace"
    ):
        call_command(
            "evaluate_duty_scheduling",
            "--year",
            "2027",
            "--size",
            "small",
            "--json",
            stdout=StringIO(),
            stderr=StringIO(),
        )

    assert generated[setup_generated:] == []
    assert storage.deleted == []
    assert Member.objects.filter(username="dutydemo-old").exists()
