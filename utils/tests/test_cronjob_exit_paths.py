"""Each way ``BaseCronJobCommand.handle`` can end, and what the caller sees.

A run that did not execute the job has to raise ``CommandError`` so that the
process exits non-zero: a scheduler that sees exit 0 records a successful run
and does not try again (#1326).
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError, OutputWrapper
from django.db import DatabaseError
from django.utils import timezone

from utils.management.commands.base_cronjob import BaseCronJobCommand
from utils.models import CronJobLock

JOB = "exit_path_job"


class ExitPathCommand(BaseCronJobCommand):
    job_name = JOB
    max_execution_time = timedelta(minutes=30)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ran = 0
        self.fail = False

    def execute_job(self, *args, **options):
        self.ran += 1
        if self.fail:
            raise RuntimeError("job blew up")
        return "done"


def run(command, **options):
    out = StringIO()
    options.setdefault("verbosity", 1)
    try:
        result = command.handle(stdout=OutputWrapper(out), **options)
    finally:
        command.output = out.getvalue()
    return result


def hold_lock(locked_by="other-pod-1", minutes=20):
    return CronJobLock.objects.create(
        job_name=JOB,
        locked_by=locked_by,
        expires_at=timezone.now() + timedelta(minutes=minutes),
    )


@pytest.mark.django_db
def test_a_normal_run_executes_the_job_and_releases_the_lock():
    command = ExitPathCommand()

    assert run(command) == "done"

    assert command.ran == 1
    assert not CronJobLock.objects.filter(job_name=JOB).exists()


@pytest.mark.django_db
def test_a_failing_job_raises_and_releases_the_lock():
    command = ExitPathCommand()
    command.fail = True

    with pytest.raises(RuntimeError, match="job blew up"):
        run(command)

    assert not CronJobLock.objects.filter(job_name=JOB).exists()


@pytest.mark.django_db
def test_a_run_skipped_for_a_held_lock_does_not_exit_cleanly():
    lock = hold_lock()
    command = ExitPathCommand()

    with pytest.raises(CommandError) as excinfo:
        run(command)

    assert command.ran == 0
    message = str(excinfo.value)
    assert JOB in message
    assert "other-pod-1" in message
    assert "did not run" in message
    # The holder's lock is left alone, and the existing log line is kept.
    lock.refresh_from_db()
    assert lock.locked_by == "other-pod-1"
    assert "already running on other-pod-1" in command.output


@pytest.mark.django_db
def test_a_held_lock_is_reported_even_at_verbosity_zero():
    hold_lock()
    command = ExitPathCommand()

    with pytest.raises(CommandError, match="other-pod-1"):
        run(command, verbosity=0)

    assert command.ran == 0


@pytest.mark.django_db
def test_an_expired_lock_is_taken_over_and_the_job_runs():
    hold_lock(minutes=-1)
    command = ExitPathCommand()

    with patch.object(CronJobLock, "cleanup_expired_locks", return_value=0):
        assert run(command) == "done"

    assert command.ran == 1
    assert not CronJobLock.objects.filter(job_name=JOB).exists()


@pytest.mark.django_db
def test_a_lock_cleanup_error_does_not_exit_cleanly():
    command = ExitPathCommand()

    with patch.object(
        CronJobLock, "cleanup_expired_locks", side_effect=DatabaseError("db is down")
    ):
        with pytest.raises(CommandError, match="db is down") as excinfo:
            run(command)

    assert command.ran == 0
    assert "did not run" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, DatabaseError)


@pytest.mark.django_db
def test_an_error_while_reading_the_existing_lock_does_not_exit_cleanly():
    hold_lock()
    command = ExitPathCommand()

    with patch.object(
        CronJobLock.objects,
        "select_for_update",
        side_effect=DatabaseError("lock not available"),
    ):
        with pytest.raises(CommandError, match="lock not available") as excinfo:
            run(command)

    assert command.ran == 0
    assert "did not run" in str(excinfo.value)
    assert command.lock_acquired is False


@pytest.mark.django_db
def test_force_runs_the_job_despite_a_held_lock():
    lock = hold_lock()
    command = ExitPathCommand()

    assert run(command, force=True) == "done"

    assert command.ran == 1
    assert CronJobLock.objects.filter(pk=lock.pk).exists()


@pytest.mark.django_db
def test_a_dry_run_runs_the_job_without_a_lock():
    lock = hold_lock()
    command = ExitPathCommand()

    assert run(command, dry_run=True) == "done"

    assert command.ran == 1
    assert CronJobLock.objects.filter(pk=lock.pk).exists()


@pytest.mark.django_db
def test_a_dry_run_still_fails_when_lock_cleanup_fails():
    command = ExitPathCommand()

    with patch.object(
        CronJobLock, "cleanup_expired_locks", side_effect=DatabaseError("db is down")
    ):
        with pytest.raises(CommandError):
            run(command, dry_run=True)

    assert command.ran == 0


@pytest.mark.django_db
def test_a_lock_that_cannot_be_released_is_reported_with_its_expiry():
    command = ExitPathCommand()
    real_filter = CronJobLock.objects.filter

    def failing_filter(*args, **kwargs):
        if "locked_by" in kwargs:
            raise DatabaseError("connection lost")
        return real_filter(*args, **kwargs)

    with patch.object(CronJobLock.objects, "filter", side_effect=failing_filter):
        # The job itself succeeded, so the run is still a success.
        assert run(command, verbosity=0) == "done"

    assert command.ran == 1
    assert "connection lost" in command.output
    lock = CronJobLock.objects.get(job_name=JOB)
    assert f"expires at {lock.expires_at.isoformat()}" in command.output


@pytest.mark.django_db
def test_an_unexpected_error_creating_the_lock_propagates_and_the_job_does_not_run():
    command = ExitPathCommand()

    with patch.object(
        CronJobLock.objects, "create", side_effect=DatabaseError("connection lost")
    ):
        with pytest.raises(DatabaseError, match="connection lost"):
            run(command)

    assert command.ran == 0
