"""The app and systemd entry points share literal .env parsing."""

import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment

ROLE_DIR = Path(__file__).parents[1]
TEMPLATES = ROLE_DIR / "templates"


def test_shared_loader_preserves_quotes_backslashes_and_dollar_signs(tmp_path):
    app_home = tmp_path / "opt" / "m2s"
    app_dir = app_home / "app"
    app_dir.mkdir(parents=True)
    (app_dir / ".env").write_text(
        'SPECIAL_VALUE="quoted $HOME \\\\server" with spaces\n', encoding="utf-8"
    )
    loader = (
        Environment()
        .from_string((TEMPLATES / "m2s-env-exec.sh.j2").read_text())
        .render(m2s_app_home=str(app_home))
    )
    loader_path = tmp_path / "m2s-env-exec"
    loader_path.write_text(loader, encoding="utf-8")

    result = subprocess.run(
        ["bash", str(loader_path), "bash", "-c", 'printf %s "$SPECIAL_VALUE"'],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == '"quoted $HOME \\\\server" with spaces'

    (app_home / ".env.pending").write_text("SPECIAL_VALUE=pending\n", encoding="utf-8")
    pending = subprocess.run(
        ["bash", str(loader_path), "--pending", "printenv", "SPECIAL_VALUE"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert pending.stdout.strip() == "pending"


def test_all_single_host_command_services_use_shared_loader():
    for name in (
        "manage.sh.j2",
        "gunicorn.service.j2",
        "scheduled-job.service.j2",
        "m2s-cleanup-login-attempts.service.j2",
    ):
        source = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "/usr/local/bin/m2s-env-exec" in source
        assert "EnvironmentFile=" not in source


def test_deploy_and_tagged_commands_install_and_use_shared_loader():
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    install = next(
        task
        for task in tasks
        if task.get("name") == "Install shared literal environment loader"
    )
    assert {"postfix", "scheduled_jobs"} <= set(install["tags"])
    assert "notify" not in install

    migrate = next(
        task for task in tasks if task.get("name") == "Run Django migrations"
    )
    collectstatic = next(
        task for task in tasks if task.get("name") == "Collect static files"
    )
    handler = (ROLE_DIR / "handlers/main.yml").read_text()
    assert "/usr/local/bin/m2s-env-exec" in migrate["ansible.builtin.command"]["cmd"]
    assert (
        "/usr/local/bin/m2s-env-exec" in collectstatic["ansible.builtin.command"]["cmd"]
    )
    assert "/usr/local/bin/m2s-env-exec" in handler

    guard = tasks[0]
    assert guard["tags"] == ["mail", "postfix"]

    restart_markers = {
        "Clone or update application repository": "Record pending Gunicorn restart after repository update",
        "Deploy single-host settings module": "Record pending Gunicorn restart after settings update",
        "Install Python requirements": "Record pending Gunicorn restart after requirements update",
        "Compare staged and active Django environments": "Record pending Gunicorn restart after environment update",
        "Deploy Gunicorn configuration": "Record pending Gunicorn restart after Gunicorn config update",
        "Deploy Gunicorn systemd service": "Record pending Gunicorn restart after unit update",
    }
    task_names = [task.get("name") for task in tasks]
    for trigger, marker in restart_markers.items():
        assert task_names[task_names.index(trigger) + 1] == marker

    enable_gunicorn = next(
        task
        for task in tasks
        if task.get("name") == "Enable and start Gunicorn service"
    )
    assert enable_gunicorn["when"] == "not (m2s_stage_mail_environment | bool)"


def test_postfix_tag_updates_settings_and_unit_before_gunicorn_restart():
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    for name in (
        "Install shared literal environment loader",
        "Deploy single-host settings module",
        "Deploy manage.sh wrapper script",
        "Deploy Gunicorn systemd service",
        "Deploy Django environment file",
    ):
        task = next(task for task in tasks if task.get("name") == name)
        assert "postfix" in task["tags"]
        assert "mail" in task["tags"]

    handlers = yaml.safe_load((ROLE_DIR / "handlers/main.yml").read_text())
    restart = next(task for task in handlers if task.get("name") == "Restart gunicorn")
    assert restart["ansible.builtin.systemd"]["daemon_reload"] is True
    assert restart["when"] == "not (m2s_stage_mail_environment | bool)"

    playbook = yaml.safe_load(
        (
            ROLE_DIR.parents[3] / "infrastructure/ansible/playbooks/single-host.yml"
        ).read_text()
    )[0]
    for task in playbook["pre_tasks"]:
        if (
            task.get("name", "").startswith("Require ")
            and "SMTP" in task.get("name", "")
            or task.get("name") == "Require mail API credentials for inbound lists"
        ):
            assert {"mail", "postfix"} <= set(task["tags"])

    post_tasks = playbook["post_tasks"]
    names = [task["name"] for task in post_tasks]
    assert (
        names.index("Flush deployment handlers after all roles succeed")
        < names.index("Restart Postfix after a pending configuration update")
        < names.index("Ensure Postfix is active before switching Django mail routing")
        < names.index(
            "Verify authenticated loopback SMTP before activating Django routing"
        )
        < names.index("Publish the verified Django environment")
        < names.index("Activate Gunicorn only after the configured mail route is ready")
        < names.index("Wait for Django before completing the mail cutover")
        < names.index("Sync inbound aliases after Django is ready")
        < names.index("Clear pending Gunicorn restart after successful switch")
    )
    assert all(
        {"app", "application", "mail", "postfix"} <= set(task["tags"])
        for task in post_tasks[:10]
    )
    assert all("scheduled_jobs" not in task["tags"] for task in post_tasks[:10])


def test_restart_markers_guard_registers_skipped_under_mail_tags():
    # A --tags mail/postfix run selects the tagged marker tasks but skips
    # untagged register sources (the role is invoked with [app, application]
    # tags).  Markers referencing such registers must guard with `is defined`
    # instead of aborting the play on an undefined variable.
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    registers = {task["register"]: task for task in tasks if "register" in task}
    markers = [
        task
        for task in tasks
        if str(task.get("name", "")).startswith("Record pending Gunicorn restart")
    ]
    assert len(markers) == 6
    for marker in markers:
        when = marker["when"]
        clauses = when if isinstance(when, list) else [when]
        for register, source in registers.items():
            if not any(register in clause for clause in clauses):
                continue
            marker_tags = set(marker.get("tags", []))
            source_tags = set(source.get("tags", []))
            if not marker_tags <= source_tags:
                assert any(
                    f"{register} is defined" in clause for clause in clauses
                ), f"{marker['name']} must guard {register}"


def test_staged_environment_pending_file_is_cleaned_up_after_publish():
    playbook = yaml.safe_load(
        (
            ROLE_DIR.parents[3] / "infrastructure/ansible/playbooks/single-host.yml"
        ).read_text()
    )[0]
    post_tasks = playbook["post_tasks"]
    names = [task["name"] for task in post_tasks]
    cleanup_name = "Remove staged Django environment pending file"
    assert cleanup_name in names
    assert names.index("Publish the verified Django environment") < names.index(
        cleanup_name
    )
    cleanup = post_tasks[names.index(cleanup_name)]
    assert cleanup["ansible.builtin.file"]["path"] == "{{ m2s_app_home }}/.env.pending"
    assert cleanup["ansible.builtin.file"]["state"] == "absent"
    when = cleanup["when"]
    clauses = when if isinstance(when, list) else [when]
    assert "not ansible_check_mode" in clauses
    # The cleanup must not be gated on mail_server_enabled: if mail staging
    # is later disabled, a stale .env.pending on disk still has to be removed.
    assert not any("mail_server_enabled" in clause for clause in clauses)
    assert {"app", "application", "mail", "postfix"} <= set(cleanup["tags"])


def test_environment_staging_is_opt_in_for_the_coordinating_playbook():
    to_bool = pytest.importorskip("ansible.plugins.filter.core").to_bool
    defaults = yaml.safe_load((ROLE_DIR / "defaults/main.yml").read_text())
    playbooks = ROLE_DIR.parents[1] / "playbooks"
    single_host = yaml.safe_load((playbooks / "single-host.yml").read_text())[0]
    test_app = yaml.safe_load((playbooks / "test-m2s-app.yml").read_text())[0]
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    deploy = next(
        task for task in tasks if task.get("name") == "Deploy Django environment file"
    )
    env = Environment()
    env.filters["bool"] = to_bool
    destination = env.from_string(deploy["ansible.builtin.template"]["dest"])

    assert "m2s_stage_mail_environment" not in test_app.get("vars", {})
    assert defaults["m2s_stage_mail_environment"] is False
    assert (
        destination.render(
            m2s_app_home="/opt/m2s",
            mail_server_enabled=True,
            m2s_stage_mail_environment=defaults["m2s_stage_mail_environment"],
        )
        == "/opt/m2s/app/.env"
    )
    assert (
        destination.render(m2s_app_home="/opt/m2s", m2s_stage_mail_environment=True)
        == "/opt/m2s/.env.pending"
    )

    opt_in = env.from_string(single_host["vars"]["m2s_stage_mail_environment"])
    assert opt_in.render(m2s_use_local_list_submission=True) == "True"
    assert opt_in.render(m2s_use_local_list_submission=False) == "False"


def test_identical_second_deploy_does_not_request_gunicorn_restart(tmp_path):
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    marker = next(
        task
        for task in tasks
        if task.get("name")
        == "Record pending Gunicorn restart after environment update"
    )
    compare = Environment().compile_expression(marker["when"][-1])
    pending = tmp_path / ".env.pending"
    active = tmp_path / ".env"

    def needs_restart():
        def stat(path):
            return (
                {"checksum": sha256(path.read_bytes()).hexdigest()}
                if path.exists()
                else {}
            )

        return compare(
            django_environment_files={
                "results": [{"stat": stat(path)} for path in (pending, active)]
            }
        )

    candidate = "EMAIL_HOST=127.0.0.1\n"
    pending.write_text(candidate)
    assert needs_restart()
    active.write_text(candidate)
    pending.unlink()

    pending.write_text(candidate)
    assert not needs_restart()
    pending.write_text("EMAIL_HOST=smtp.example.invalid\n")
    assert needs_restart()


def test_loopback_smtp_verification_does_not_force_check_mode():
    # Forcing check_mode: false here would run the loopback SASL login in
    # every --check run, but check mode never stages .env.pending and the
    # loader exits non-zero on a missing file, failing all dry runs.
    playbook = yaml.safe_load(
        (
            ROLE_DIR.parents[3] / "infrastructure/ansible/playbooks/single-host.yml"
        ).read_text()
    )[0]
    verify = next(
        task
        for task in playbook["post_tasks"]
        if task["name"]
        == "Verify authenticated loopback SMTP before activating Django routing"
    )
    assert verify.get("check_mode") is not False


def test_application_preparation_retries_without_a_new_checkout():
    to_bool = pytest.importorskip("ansible.plugins.filter.core").to_bool
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    by_name = {task["name"]: task for task in tasks}
    env = Environment()
    env.filters["bool"] = to_bool
    flags = by_name["Select application preparation steps for this deployment"][
        "ansible.builtin.set_fact"
    ]

    def retry_flags(migration_pending, static_pending):
        context = {
            "git_result": {"changed": False},
            "m2s_preparation_status": {
                "results": [
                    {"stat": {"exists": migration_pending}},
                    {"stat": {"exists": static_pending}},
                ]
            },
        }
        return tuple(env.from_string(value).render(context) for value in flags.values())

    assert retry_flags(False, False) == ("False", "False")
    assert retry_flags(True, False) == ("True", "False")
    assert retry_flags(False, True) == ("False", "True")
    assert by_name["Run Django migrations"]["when"] == "m2s_run_migrations | bool"
    names = list(by_name)
    assert (
        names.index("Record application preparation before running it")
        < names.index("Run Django migrations")
        < names.index("Clear migration marker after success")
    )
    assert (
        names.index("Record application preparation before running it")
        < names.index("Install frontend dependencies for static vendoring")
        < names.index("Vendor PDF.js static assets")
        < names.index("Collect static files")
        < names.index("Ensure static files ownership")
        < names.index("Clear static preparation marker after success")
    )


def test_mail_only_cutover_blocks_while_application_preparation_is_pending():
    playbook = yaml.safe_load(
        (ROLE_DIR.parents[1] / "playbooks/single-host.yml").read_text()
    )[0]
    post_tasks = {task["name"]: task for task in playbook["post_tasks"]}
    check = post_tasks[
        "Check application preparation before activating staged mail settings"
    ]
    gate = post_tasks["Require completed application preparation before mail cutover"]
    assert check["loop"] == "{{ m2s_app_preparation_markers.values() | list }}"
    assert {"mail", "postfix"} <= set(check["tags"]) & set(gate["tags"])
    names = list(post_tasks)
    assert (
        names.index(check["name"])
        < names.index(gate["name"])
        < names.index("Publish the verified Django environment")
        < names.index("Activate Gunicorn only after the configured mail route is ready")
    )
    ready = Environment().compile_expression(gate["ansible.builtin.assert"]["that"])
    for migrate, collectstatic, expected in (
        (False, False, True),
        (True, False, False),
        (False, True, False),
    ):
        status = {
            "results": [
                {"stat": {"exists": pending}} for pending in (migrate, collectstatic)
            ]
        }
        assert ready(m2s_pending_preparation=status) is expected


def test_partial_mail_deploy_checks_preparation_before_writing_environment():
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    names = [task["name"] for task in tasks]
    check = tasks[names.index("Check unfinished application preparation")]
    gate = tasks[
        names.index("Require completed preparation in partial mail deployments")
    ]
    assert (
        names.index(check["name"])
        < names.index(gate["name"])
        < names.index("Deploy Django environment file")
    )
    assert {"mail", "postfix"} <= set(check["tags"]) & set(gate["tags"])
    assert "m2s_stage_mail_environment" not in str(gate["when"])
    ready = Environment().compile_expression(gate["ansible.builtin.assert"]["that"])
    assert not ready(m2s_preparation_status={"results": [{"stat": {"exists": True}}]})
    assert ready(m2s_preparation_status={"results": [{"stat": {"exists": False}}]})


def test_single_host_env_docs_describe_literal_values():
    docs = (
        ROLE_DIR.parents[3] / "docs/deployment-configuration-reference.md"
    ).read_text()
    assert "do not add enclosing quotes or shell" in docs
    assert "quote values containing" not in docs
