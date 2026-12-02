"""Keep single-host systemd jobs in sync with the active GKE CronJobs."""

import re
from pathlib import Path

import yaml
from jinja2 import Template

ANSIBLE = Path(__file__).resolve().parents[1]
ROLE = ANSIBLE / "roles" / "m2s-app"

CRON_TO_CALENDAR = {
    "0 3 * * *": "*-*-* 03:00:00 UTC",
    "0 8 * * *": "*-*-* 08:00:00 UTC",
    "*/10 * * * *": "*-*-* *:00/10:00 UTC",
    "0 6 * * *": "*-*-* 06:00:00 UTC",
    "*/15 * * * *": "*-*-* *:00/15:00 UTC",
    "0 10 * * 1": "Mon *-*-* 10:00:00 UTC",
    "0 7 1 * *": "*-*-01 07:00:00 UTC",
}


def test_single_host_matches_active_gke_jobs():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    jobs = defaults["m2s_scheduled_jobs"]
    single_host = {job.get("command", job["name"]): job for job in jobs}
    assert len(single_host) == len(
        jobs
    ), "Every scheduled service needs a unique command"
    assert len({job["name"] for job in jobs}) == len(jobs)

    manifest = (
        ANSIBLE / "roles" / "gke-deploy" / "templates" / "k8s-cronjobs.yml.j2"
    ).read_text()
    gke = {}
    for section in manifest.split("\n---"):
        if not re.search(r"(?m)^kind: CronJob$", section):
            continue  # Disabled/commented-out jobs are not deployed.
        schedule = re.search(r'(?m)^  schedule: "([^"]+)"', section)
        assert "- manage.py" in section
        command = re.search(r"(?m)^\s+- (\w+)$", section.split("- manage.py", 1)[1])
        assert schedule and command
        gke[command[1]] = (schedule[1], section)

    cleanup_schedule, _cleanup_section = gke.pop("cleanup_login_attempts")
    assert cleanup_schedule == "0 * * * *"
    assert set(single_host) == set(gke)

    service_template = Template(
        (ROLE / "templates" / "scheduled-job.service.j2").read_text()
    )
    timer_template = Template(
        (ROLE / "templates" / "scheduled-job.timer.j2").read_text()
    )
    for command, job in single_host.items():
        schedule, section = gke[command]
        assert job["calendar"] == CRON_TO_CALENDAR[schedule]
        deadline = re.search(r"activeDeadlineSeconds: (\d+)", section)
        assert deadline and job["timeout"] == int(deadline[1])
        if job.get("arguments"):
            assert f"- {job['arguments']}" in section

        context = dict(
            item=job,
            m2s_app_user="m2s",
            m2s_app_group="m2s",
            m2s_app_home="/opt/m2s",
            m2s_venv_path="/opt/m2s/venv",
            m2s_log_dir="/var/log/m2s",
        )
        service = service_template.render(**context)
        timer = timer_template.render(**context)
        assert (
            f'ExecStart=/usr/local/bin/m2s-scheduled-job "/var/log/m2s/cron.log" '
            f"/opt/m2s/venv/bin/python manage.py {command}"
        ) in service
        assert "User=m2s" in service
        assert "UMask=0027" in service
        assert "StandardOutput=append:" not in service
        assert "StandardError=append:" not in service
        assert "--verbosity=1" in service
        assert "EnvironmentFile=/opt/m2s/app/.env" in service
        assert f"TimeoutStartSec={job['timeout']}s" in service
        assert f"OnCalendar={job['calendar']}" in timer
        assert f"Unit=m2s-{job['name']}.service" in timer
        assert "Persistent=true" in timer

    cleanup_service = (
        ROLE / "templates" / "m2s-cleanup-login-attempts.service.j2"
    ).read_text()
    cleanup_timer = (
        ROLE / "templates" / "m2s-cleanup-login-attempts.timer.j2"
    ).read_text()
    assert "cleanup_login_attempts --verbosity=1" in cleanup_service
    assert "EnvironmentFile={{ m2s_app_home }}/app/.env" in cleanup_service
    assert "TimeoutStartSec=300" in cleanup_service
    assert "OnCalendar=*-*-* *:00:00 UTC" in cleanup_timer


def test_scheduled_job_tasks_reconcile_removed_timers_without_stopping_axes():
    tasks = yaml.safe_load((ROLE / "tasks" / "scheduled_jobs.yml").read_text())
    find_task = next(
        task
        for task in tasks
        if task["name"] == "Find installed Django scheduled job timers"
    )
    assert find_task["ansible.builtin.find"]["patterns"] == "m2s-*.timer"

    stop_task = next(
        task
        for task in tasks
        if task["name"]
        == "Stop and disable Django scheduled job timers no longer configured"
    )
    assert stop_task["ansible.builtin.systemd"]["state"] == "stopped"
    assert stop_task["ansible.builtin.systemd"]["enabled"] is False
    assert any(
        "m2s-cleanup-login-attempts.timer" in condition
        for condition in stop_task["when"]
    )


def test_stats_dump_exports_are_blocked_in_all_media_serving_nginx_templates():
    template_dir = ANSIBLE / "roles" / "nginx" / "templates"
    for template_name in (
        "m2s-ssl.conf.j2",
        "m2s-nossl.conf.j2",
        "m2s-public-proxy.conf.j2",
    ):
        raw_template = (template_dir / template_name).read_text()
        # Check the rendered default prefix and an operator-overridden one so the
        # deny rule tracks nginx_media_url instead of a hardcoded /media/ prefix.
        for media_url in ("/media/", "/uploads/"):
            rendered = Template(raw_template).render(
                nginx_media_url=media_url,
                nginx_https_port=443,
            )
            private_location = (
                f"location ^~ {media_url}exports/stats_dumps/ {{\n        deny all;"
            )
            assert private_location in rendered
            assert rendered.index(private_location) < rendered.index(
                f"location {media_url} {{"
            )


def test_job_filter_respects_global_individual_and_stats_controls():
    import pytest

    pytest.importorskip("ansible", reason="Requires Ansible template evaluation")
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar

    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    tasks = yaml.safe_load((ROLE / "tasks" / "scheduled_jobs.yml").read_text())
    expression = tasks[0]["ansible.builtin.set_fact"]["m2s_enabled_scheduled_jobs"]
    try:
        from ansible.template import trust_as_template
    except ImportError:
        pass  # Ansible < 2.19 does not enforce template trust.
    else:
        expression = trust_as_template(expression)
    all_names = {job["name"] for job in defaults["m2s_scheduled_jobs"]}
    for overrides, excluded in [
        ({}, set()),
        (
            {"m2s_disabled_scheduled_jobs": ["notify-aging-logsheets"]},
            {"notify-aging-logsheets"},
        ),
        ({"m2s_stats_dump_outbox_enabled": False}, {"process-stats-dump-outbox"}),
        ({"m2s_cronjobs_enabled": False}, all_names),
    ]:
        templar = Templar(loader=DataLoader(), variables=defaults | overrides)
        selected = templar.template(expression)
        assert {job["name"] for job in selected} == all_names - excluded


def test_cron_log_setup_runs_without_root_privileges():
    tasks = yaml.safe_load((ROLE / "tasks" / "scheduled_jobs.yml").read_text())
    task = next(
        task for task in tasks if task["name"] == "Ensure scheduled job log exists"
    )
    assert task["become"] is True
    assert task["become_user"] == "{{ m2s_app_user }}"
    assert task["ansible.builtin.file"]["mode"] == "0640"
    assert task["ansible.builtin.file"]["access_time"] == "preserve"
    assert task["ansible.builtin.file"]["modification_time"] == "preserve"


def test_scheduled_job_wrapper_preserves_arguments_output_and_failure(tmp_path):
    import subprocess
    import sys

    wrapper = ROLE / "templates" / "scheduled-job-wrapper.sh.j2"
    log = tmp_path / "cron log"
    for _ in range(2):
        result = subprocess.run(
            [
                "/bin/sh",
                str(wrapper),
                str(log),
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1], flush=True); "
                "print('error', file=sys.stderr); sys.exit(7)",
                "literal $value; argument",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 7
        assert result.stdout == result.stderr == ""
    assert log.read_text() == "literal $value; argument\nerror\n" * 2


def test_disabled_jobs_do_not_require_log_or_wrapper_setup():
    tasks = yaml.safe_load((ROLE / "tasks" / "scheduled_jobs.yml").read_text())
    for name in (
        "Ensure scheduled job log exists",
        "Install unprivileged scheduled job wrapper",
    ):
        task = next(task for task in tasks if task["name"] == name)
        assert task["when"] == "m2s_enabled_scheduled_jobs | length > 0"


def test_cron_logging_retains_rename_rotation():
    policy = (ROLE / "templates" / "logrotate.j2").read_text()
    assert "copytruncate" not in policy
    assert "delaycompress" in policy
    assert "daily" in policy
    assert "create 0640" in policy


def test_timer_reconciliation_precedes_log_maintenance():
    tasks = yaml.safe_load((ROLE / "tasks" / "scheduled_jobs.yml").read_text())
    names = [task["name"] for task in tasks]
    reconciliation = next(
        name
        for name in names
        if name
        in (
            "Enable Django scheduled job timers",
            "Reconcile Django scheduled job files and timer states",
        )
    )
    assert names.index(reconciliation) < names.index("Ensure scheduled job log exists")
    assert names.index("Install unprivileged scheduled job wrapper") < names.index(
        reconciliation
    )
