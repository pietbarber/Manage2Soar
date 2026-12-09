from pathlib import Path

import yaml

TASKS = Path(__file__).with_name("tasks") / "main.yml"


def _tasks_by_name():
    return {task.get("name"): task for task in yaml.safe_load(TASKS.read_text())}


def test_api_url_validation_is_gated_on_mail_sync_enabled():
    # Send-only hosts (mail enabled, inbound disabled) derive an external
    # HTTP API URL from m2s_site_url and never call it; validating it there
    # would fail deployment (PR #1190 review).
    task = _tasks_by_name()["Validate mail-sync API URL when sync is enabled"]

    assert task["when"] == "m2s_mail_sync_enabled | bool"
    conditions = " ".join(task["ansible.builtin.assert"]["that"])
    assert "_api_url is match" in conditions


def test_tenant_config_validation_does_not_check_api_url():
    task = _tasks_by_name()["Validate mail-sync tenant configuration"]

    conditions = " ".join(task["ansible.builtin.assert"]["that"])
    assert "_api_url" not in conditions
    assert "_api_url" not in task["vars"]


def test_account_migration_block_is_not_gated_on_mail_sync_enabled():
    tasks = _tasks_by_name()

    migration = tasks["Migrate the alias publisher and filter account safely"]
    assert "m2s_mail_sync_enabled" not in str(migration.get("when", ""))
