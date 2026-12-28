"""Keep single-host systemd jobs in sync with the active GKE CronJobs."""

import shlex
import subprocess
import sys
from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined, Template

ANSIBLE = Path(__file__).resolve().parents[1]
ROLE = ANSIBLE / "roles" / "m2s-app"
ROOT = ANSIBLE.parents[1]
GKE = ANSIBLE / "roles" / "gke-deploy"

CRON_TO_CALENDAR = {
    "0 * * * *": "*-*-* *:00:00 UTC",
    "10 3 * * *": "*-*-* 03:10:00 UTC",
    "20 3 * * *": "*-*-* 03:20:00 UTC",
    "0 7 * * *": "*-*-* 07:00:00 UTC",
    "0 9 * * 0": "Sun *-*-* 09:00:00 UTC",
    "0 3 * * *": "*-*-* 03:00:00 UTC",
    "0 8 * * *": "*-*-* 08:00:00 UTC",
    "*/10 * * * *": "*-*-* *:00/10:00 UTC",
    "0 6 * * *": "*-*-* 06:00:00 UTC",
    "*/15 * * * *": "*-*-* *:00/15:00 UTC",
    "0 10 * * 1": "Mon *-*-* 10:00:00 UTC",
    "0 7 1 * *": "*-*-01 07:00:00 UTC",
}


def _cronjobs(manifest):
    jobs = {}
    for document in filter(None, yaml.safe_load_all(manifest)):
        assert document["kind"] == "CronJob"
        spec = document["spec"]
        job = spec["jobTemplate"]["spec"]
        container = job["template"]["spec"]["containers"][0]
        assert spec["timeZone"] == "UTC"
        assert spec["concurrencyPolicy"] == "Forbid"
        assert container["command"][:2] == ["python", "manage.py"]
        command, *arguments = container["command"][2:]
        assert command not in jobs
        jobs[command] = spec["schedule"], job["activeDeadlineSeconds"], arguments
    return jobs


def test_deployment_schedules_agree():
    import pytest

    pytest.importorskip("ansible", reason="Requires Ansible template evaluation")
    defaults = _role_defaults()
    jobs = defaults["m2s_scheduled_jobs"]
    single_host = {job.get("command", job["name"]): job for job in jobs}
    assert len(single_host) == len(jobs)
    assert len({job["name"] for job in jobs}) == len(jobs)

    environment = Environment(undefined=StrictUndefined)
    environment.filters["bool"] = bool
    template = environment.from_string(
        (GKE / "templates" / "k8s-cronjobs.yml.j2").read_text()
    )
    gke = _cronjobs(
        template.render(
            scheduled_jobs=defaults["m2s_schedule_catalog"],
            gke_club_prefix="testclub",
            gke_deployment_name="test-app",
            gke_namespace="test-ns",
            gke_multi_tenant=True,
            gke_cronjobs_suspended=False,
            gke_image_name="example/app",
            gke_computed_image_tag="test",
            gke_secret_name="test-env",
            gke_gcp_credentials_path="/app/gcp-credentials.json",
            gke_gcp_credentials_filename="gcp-credentials.json",
            gke_gcp_sa_secret_name="gcp-sa-key",
        )
    )
    root = _cronjobs((ROOT / "k8s-cronjobs.yaml").read_text())
    assert gke == root | {"clearsessions": ("0 3 * * *", 300, [])}
    for command, schedule in {
        "close_billing_periods": "*/15 * * * *",
        "notify_pending_sprs": "0 7 * * *",
        "expire_past_swap_requests": "10 3 * * *",
        "remind_open_swap_requests": "20 3 * * *",
        "send_maintenance_digest": "0 9 * * 0",
    }.items():
        assert gke[command][0] == schedule

    cleanup_schedule, cleanup_timeout, cleanup_args = gke.pop("cleanup_login_attempts")
    assert set(single_host) == set(gke)

    service_template = Template(
        (ROLE / "templates" / "scheduled-job.service.j2").read_text()
    )
    timer_template = Template(
        (ROLE / "templates" / "scheduled-job.timer.j2").read_text()
    )
    for command, job in single_host.items():
        schedule, deadline, arguments = gke[command]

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
        exec_start = next(
            line for line in service.splitlines() if line.startswith("ExecStart=")
        )
        assert shlex.split(exec_start.removeprefix("ExecStart=")) == [
            "/usr/local/bin/m2s-scheduled-job",
            "/var/log/m2s/cron.log",
            "/usr/local/bin/m2s-env-exec",
            "/opt/m2s/venv/bin/python",
            "manage.py",
            command,
            *(arguments if command != "clearsessions" else ["--verbosity=1"]),
        ]
        assert "User=m2s" in service
        assert "UMask=0027" in service
        assert "StandardOutput=append:" not in service
        assert "StandardError=append:" not in service
        assert "--verbosity=1" in service
        assert "EnvironmentFile=" not in service
        assert f"TimeoutStartSec={deadline}s" in service
        assert f"OnCalendar={CRON_TO_CALENDAR[schedule]}" in timer
        assert f"Unit=m2s-{job['name']}.service" in timer
        assert "Persistent=true" in timer

    context = dict(
        m2s_cleanup_login_attempts_job=defaults["m2s_cleanup_login_attempts_job"],
        m2s_app_user="m2s",
        m2s_app_group="m2s",
        m2s_app_home="/opt/m2s",
        m2s_venv_path="/opt/m2s/venv",
    )
    cleanup_service = environment.from_string(
        (ROLE / "templates" / "m2s-cleanup-login-attempts.service.j2").read_text()
    ).render(**context)
    cleanup_timer = environment.from_string(
        (ROLE / "templates" / "m2s-cleanup-login-attempts.timer.j2").read_text()
    ).render(**context)
    assert "/usr/local/bin/m2s-env-exec" in cleanup_service
    assert f"cleanup_login_attempts {' '.join(cleanup_args)}" in cleanup_service
    assert "EnvironmentFile=" not in cleanup_service
    assert f"TimeoutStartSec={cleanup_timeout}" in cleanup_service
    assert f"OnCalendar={CRON_TO_CALENDAR[cleanup_schedule]}" in cleanup_timer


def test_standalone_manifest_is_generated_from_schedule_catalog():
    rendered = subprocess.check_output(
        [sys.executable, str(ROOT / "infrastructure/scripts/render-k8s-cronjobs.py")],
        text=True,
    )
    assert (ROOT / "k8s-cronjobs.yaml").read_text() == rendered


def _role_defaults():
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader, lookup_loader
    from ansible.template import Templar

    if lookup_loader.get("ansible.builtin.file") is None:
        init_plugin_loader()
    loader = DataLoader()
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    schedule_keys = (
        "m2s_schedule_catalog",
        "m2s_scheduled_jobs",
        "m2s_cleanup_login_attempts_job",
    )
    try:
        from ansible.template import trust_as_template
    except ImportError:
        pass
    else:
        for name in schedule_keys:
            defaults[name] = trust_as_template(defaults[name])
    templar = Templar(loader=loader, variables=defaults | {"role_path": str(ROLE)})
    for name in schedule_keys:
        defaults[name] = templar.template(defaults[name])
    return defaults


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

    defaults = _role_defaults()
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
