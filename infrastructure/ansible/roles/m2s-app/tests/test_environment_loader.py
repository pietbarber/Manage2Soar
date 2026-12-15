"""The app and systemd entry points share literal .env parsing."""

import subprocess
from pathlib import Path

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
    assert "scheduled_jobs" in install["tags"]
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


def test_single_host_env_docs_describe_literal_values():
    docs = (
        ROLE_DIR.parents[3] / "docs/deployment-configuration-reference.md"
    ).read_text()
    assert "do not add enclosing quotes or shell" in docs
    assert "quote values containing" not in docs
