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
    assert install["tags"] == ["scheduled_jobs"]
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

    restart_markers = {
        "Clone or update application repository": "Record pending Gunicorn restart after repository update",
        "Deploy single-host settings module": "Record pending Gunicorn restart after settings update",
        "Install Python requirements": "Record pending Gunicorn restart after requirements update",
        "Compare staged and active Django environments": "Record pending Gunicorn restart after environment update",
    }
    task_names = [task.get("name") for task in tasks]
    for trigger, marker in restart_markers.items():
        assert task_names[task_names.index(trigger) + 1] == marker

    preview = task_names.index(
        "Detect Gunicorn configuration changes before replacing files"
    )
    marker = task_names.index(
        "Record pending Gunicorn restart before replacing configuration"
    )
    assert tasks[preview]["check_mode"] is True
    assert preview < marker < task_names.index("Deploy Gunicorn configuration")
    assert marker < task_names.index("Deploy Gunicorn systemd service")

    enable_gunicorn = next(
        task
        for task in tasks
        if task.get("name") == "Enable and start Gunicorn service"
    )
    assert enable_gunicorn["when"] == "not (m2s_defer_gunicorn_activation | bool)"
    defaults = yaml.safe_load((ROLE_DIR / "defaults/main.yml").read_text())
    env = Environment()
    env.filters["bool"] = bool
    defer = env.from_string(defaults["m2s_defer_gunicorn_activation"])
    for staged, pending, expected in (
        (False, False, "False"),
        (False, True, "True"),
        (True, False, "True"),
    ):
        assert (
            defer.render(
                m2s_stage_mail_environment=staged,
                m2s_app_pending_restart={"stat": {"exists": pending}},
            )
            == expected
        )


def test_mail_only_tags_do_not_change_the_application():
    tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    for name in (
        "Install shared literal environment loader",
        "Deploy single-host settings module",
        "Deploy manage.sh wrapper script",
        "Deploy Gunicorn systemd service",
        "Deploy Django environment file",
    ):
        task = next(task for task in tasks if task.get("name") == name)
        assert {"mail", "postfix"}.isdisjoint(task.get("tags", []))

    handlers = yaml.safe_load((ROLE_DIR / "handlers/main.yml").read_text())
    restart = next(task for task in handlers if task.get("name") == "Restart gunicorn")
    assert restart["ansible.builtin.systemd"]["daemon_reload"] is True
    assert restart["when"] == "not (m2s_defer_gunicorn_activation | bool)"

    playbook = yaml.safe_load(
        (
            ROLE_DIR.parents[3] / "infrastructure/ansible/playbooks/single-host.yml"
        ).read_text()
    )[0]
    for task in playbook["pre_tasks"]:
        if task.get("name") in {
            "Require an explicit relay decision for an external SMTP cutover",
            "Require outbound relay credentials before the SMTP cutover",
        }:
            assert task["tags"] == ["always"]
        elif (
            task.get("name", "").startswith("Require ")
            and "SMTP" in task.get("name", "")
            or task.get("name") == "Require mail API credentials for inbound lists"
        ):
            assert {"mail", "postfix"} <= set(task["tags"])

    post_tasks = playbook["post_tasks"]
    names = [task["name"] for task in post_tasks]
    assert (
        names.index("Flush deployment handlers after all roles succeed")
        < names.index("Flush pending mail handlers before mail activation")
        < names.index("Restart Postfix after a pending configuration update")
        < names.index("Ensure Postfix is active after updating the mail server")
        < names.index(
            "Verify authenticated loopback SMTP before activating Django routing"
        )
        < names.index("Resolve the members alias used for Django closeouts")
        < names.index(
            "Bootstrap the list API without switching to the pending SMTP route"
        )
        < names.index("Sync inbound aliases after Django is ready")
        < names.index("Verify the exact closeout alias before switching SMTP routes")
        < names.index("Warn when the members list resolved no closeout alias")
        < names.index("Publish the verified Django environment")
        < names.index("Activate Gunicorn only after the configured mail route is ready")
        < names.index("Wait for Django before completing the mail cutover")
        < names.index("Clear pending Gunicorn restart after successful switch")
    )
    sync_task = next(
        task
        for task in post_tasks
        if task["name"] == "Sync inbound aliases after Django is ready"
    )
    # --require-sync keeps alias sync authoritative during the cutover: a
    # paused or stale sync must fail the deployment instead of publishing.
    assert sync_task["ansible.builtin.command"]["argv"] == [
        "{{ m2s_sync_dir }}/sync-aliases.py",
        "--require-sync",
    ]
    server_tasks = {
        "Flush pending mail handlers before mail activation",
        "Check for pending Postfix activation",
        "Restart Postfix after a pending configuration update",
        "Ensure Postfix is active after updating the mail server",
        "Clear pending Postfix activation after the mail server is active",
    }
    for task in post_tasks[: names.index("Display DKIM DNS records (if mail enabled)")]:
        if task["name"] in server_tasks:
            assert task["tags"] == ["mail", "postfix"]
        else:
            assert task["tags"] == ["app", "application"]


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
    assert cleanup["tags"] == ["app", "application"]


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
        names.index("Check unfinished application preparation")
        < names.index("Record application preparation before updating the checkout")
        < names.index("Clone or update application repository")
        < names.index("Run Django migrations")
        < names.index("Clear migration marker after success")
    )
    assert (
        names.index("Record application preparation before updating the checkout")
        < names.index("Install frontend dependencies for static vendoring")
        < names.index("Vendor PDF.js static assets")
        < names.index("Collect static files")
        < names.index("Ensure static files ownership")
        < names.index("Clear static preparation marker after success")
    )


def test_cutover_blocks_while_application_preparation_is_pending():
    playbook = yaml.safe_load(
        (ROLE_DIR.parents[1] / "playbooks/single-host.yml").read_text()
    )[0]
    post_tasks = {task["name"]: task for task in playbook["post_tasks"]}
    check = post_tasks[
        "Check application preparation before activating staged mail settings"
    ]
    gate = post_tasks["Require completed application preparation before mail cutover"]
    assert check["loop"] == "{{ m2s_app_preparation_markers.values() | list }}"
    assert check["tags"] == gate["tags"] == ["app", "application"]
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


def test_single_host_env_docs_describe_literal_values():
    docs = (
        ROLE_DIR.parents[3] / "docs/deployment-configuration-reference.md"
    ).read_text()
    assert "do not add enclosing quotes or shell" in docs
    assert "quote values containing" not in docs


def test_mail_rollback_requires_the_running_app_to_leave_loopback():
    playbook = yaml.safe_load(
        (ROLE_DIR.parents[1] / "playbooks/single-host.yml").read_text()
    )[0]
    guard = next(
        task
        for task in playbook["pre_tasks"]
        if task["name"]
        == "Require the app rollback before removing the loopback listener"
    )
    assertion = guard["block"][-1]["ansible.builtin.assert"]["that"]
    env = Environment()
    for matched, pending, allowed in (
        (1, False, False),
        (0, True, False),
        (0, False, True),
    ):
        assert (
            all(
                env.compile_expression(condition)(
                    m2s_active_loopback_route={"matched": matched},
                    m2s_rollback_restart={"stat": {"exists": pending}},
                )
                for condition in assertion
            )
            == allowed
        )

    app_tasks = yaml.safe_load((ROLE_DIR / "tasks/main.yml").read_text())
    names = [task["name"] for task in app_tasks]
    assert names.index(
        "Record pending Gunicorn restart before switching away from loopback mail"
    ) + 1 == names.index("Deploy Django environment file")


def test_bootstrapping_the_list_api_keeps_the_live_smtp_connection(tmp_path):
    import sys

    playbook = yaml.safe_load(
        (ROLE_DIR.parents[1] / "playbooks/single-host.yml").read_text()
    )[0]
    bootstrap = next(
        task
        for task in playbook["post_tasks"]
        if task["name"].startswith("Bootstrap the list API")
    )
    program = bootstrap["block"][1]["ansible.builtin.command"]["argv"][-1]
    (tmp_path / "app").mkdir()
    active = tmp_path / "app/.env"
    active.write_text(
        "EMAIL_HOST=smtp.example.invalid\nEMAIL_PORT=2525\nEMAIL_HOST_USER=provider\n"
    )
    staged = tmp_path / ".env.pending"
    staged.write_text(
        "M2S_MAIL_API_KEY=site-api\nEMAIL_HOST=127.0.0.1\nEMAIL_PORT=10026\nEMAIL_HOST_PASSWORD=local-fixture\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == "environment updated"
    assert (
        active.read_text()
        == "M2S_MAIL_API_KEY=site-api\nEMAIL_HOST=smtp.example.invalid\nEMAIL_PORT=2525\nEMAIL_HOST_USER=provider\n"
    )
    assert "EMAIL_PORT=10026" in staged.read_text()
    assert active.stat().st_mode & 0o777 == 0o600
    retry = subprocess.run(
        [sys.executable, "-c", program],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not retry.stdout
