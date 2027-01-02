#!/usr/bin/env python3
"""Tests for maillist-rewriter template logic.

These tests load and execute function logic from
infrastructure/ansible/roles/postfix/templates/maillist-rewriter.py.j2
so test behavior stays aligned with the deployed script.
"""

import os
import re
import subprocess
import sys
import tempfile
import uuid
from email.message import EmailMessage
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast
from unittest.mock import Mock, mock_open, patch

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

_TEMPLATE_PATH = Path(__file__).parent / "templates" / "maillist-rewriter.py.j2"
_MAIN_CF_TEMPLATE_PATH = Path(__file__).parent / "templates" / "main.cf.j2"
_MASTER_CF_TEMPLATE_PATH = Path(__file__).parent / "templates" / "master.cf.j2"


def test_main_cf_uses_configured_tls_certificate_paths():
    main_cf = _MAIN_CF_TEMPLATE_PATH.read_text(encoding="utf-8")
    defaults = yaml.safe_load(
        (_TEMPLATE_PATH.parent.parent / "defaults" / "main.yml").read_text()
    )
    assert defaults["postfix_tls_cert_file"] == "/etc/ssl/certs/ssl-cert-snakeoil.pem"
    assert defaults["postfix_tls_key_file"] == "/etc/ssl/private/ssl-cert-snakeoil.key"
    assert "postfix_use_self_signed_cert" not in defaults
    tls_lines = "\n".join(
        line
        for line in main_cf.splitlines()
        if "smtpd_tls_" in line and "file =" in line
    )
    rendered = (
        Environment()
        .from_string(tls_lines)
        .render(
            postfix_tls_cert_file="/custom/fullchain.pem",
            postfix_tls_key_file="/custom/private.key",
        )
    )
    assert "smtpd_tls_cert_file = /custom/fullchain.pem" in rendered
    assert "smtpd_tls_key_file = /custom/private.key" in rendered

    tasks = yaml.safe_load(
        (_TEMPLATE_PATH.parent.parent / "tasks" / "main.yml").read_text()
    )
    stat_task = next(
        task
        for task in tasks
        if task.get("name") == "Check configured Postfix TLS certificate and key"
    )
    assert stat_task["ansible.builtin.stat"]["follow"] is True
    assertion = next(
        task
        for task in tasks
        if task.get("name") == "Require the configured Postfix TLS certificate pair"
    )
    checks = assertion["ansible.builtin.assert"]["that"]
    assert all("| default(false)" in check for check in checks[1:])
    assert "no_log" not in assertion

    assert "ssl-cert-snakeoil.pem" not in main_cf


def test_pending_postfix_activation_is_recorded_before_config_changes():
    tasks = yaml.safe_load(
        (_TEMPLATE_PATH.parent.parent / "tasks/main.yml").read_text()
    )
    by_name = {task["name"]: task for task in tasks}
    names = list(by_name)
    preview = "Detect changes to Postfix configuration without writing to disk"
    marker = "Persist pending Postfix activation before replacing configuration"

    assert (
        names.index(preview)
        < names.index(marker)
        < names.index("Create Postfix main.cf")
    )
    assert names.index(marker) < names.index("Create Postfix master.cf")
    assert by_name[preview]["check_mode"] is True
    assert by_name[preview]["loop"] == ["main.cf", "master.cf"]
    assert by_name[marker]["when"] == [
        "postfix_manage_activation | bool",
        "postfix_config_preview.changed",
    ]


def render_master_cf(*, postfix_rspamd_enabled: bool) -> str:
    environment = Environment()
    environment.filters["bool"] = bool
    return environment.from_string(
        _MASTER_CF_TEMPLATE_PATH.read_text(encoding="utf-8")
    ).render(
        postfix_filter_user="m2s-mail-filter",
        postfix_rspamd_enabled=postfix_rspamd_enabled,
    )


def test_rewriter_transport_limits_delivery_and_keeps_master_command_clean():
    main_cf = _MAIN_CF_TEMPLATE_PATH.read_text(encoding="utf-8")
    master_cf = _MASTER_CF_TEMPLATE_PATH.read_text(encoding="utf-8")

    assert "maillist-rewriter_destination_recipient_limit = 1" in main_cf
    assert "maillist-rewriter-inbound_destination_recipient_limit = 1" in main_cf
    assert "maillist-rewriter-submission_destination_recipient_limit = 1" in main_cf
    assert "  -o recipient_limit=1" not in master_cf
    assert "user={{ postfix_filter_user }}" in master_cf
    assert "smtpd_milters=unix:/opendkim/opendkim.sock" in master_cf


def test_filter_account_and_submission_trust_boundary_are_configured():
    master_cf = _MASTER_CF_TEMPLATE_PATH.read_text(encoding="utf-8")
    postfix_tasks = (_TEMPLATE_PATH.parent.parent / "tasks" / "main.yml").read_text(
        encoding="utf-8"
    )
    rspamd_tasks = (
        _TEMPLATE_PATH.parent.parent.parent / "rspamd" / "tasks" / "main.yml"
    ).read_text(encoding="utf-8")
    sync_defaults = (
        _TEMPLATE_PATH.parent.parent.parent / "m2s-mail-sync" / "defaults" / "main.yml"
    ).read_text(encoding="utf-8")
    sync_template = (
        _TEMPLATE_PATH.parent.parent.parent
        / "m2s-mail-sync"
        / "templates"
        / "sync-aliases.py.j2"
    ).read_text(encoding="utf-8")
    sync_launcher = (
        _TEMPLATE_PATH.parent.parent.parent
        / "m2s-mail-sync"
        / "templates"
        / "sync-aliases-launcher.sh.j2"
    ).read_text(encoding="utf-8")
    sync_tasks = (
        _TEMPLATE_PATH.parent.parent.parent / "m2s-mail-sync" / "tasks" / "main.yml"
    ).read_text(encoding="utf-8")
    single_host_playbook = (
        _TEMPLATE_PATH.parent.parent.parent.parent / "playbooks" / "single-host.yml"
    ).read_text(encoding="utf-8")
    mail_server_playbook = (
        _TEMPLATE_PATH.parent.parent.parent.parent / "playbooks" / "mail-server.yml"
    ).read_text(encoding="utf-8")
    gcp_mail_playbook = (
        _TEMPLATE_PATH.parent.parent.parent.parent / "playbooks" / "gcp-mail-server.yml"
    ).read_text(encoding="utf-8")
    postfix_task_list = yaml.safe_load(postfix_tasks)
    postfix_user_task = next(
        task["ansible.builtin.user"]
        for task in postfix_task_list
        if task.get("ansible.builtin.user", {}).get("name")
        == "{{ postfix_filter_user }}"
    )
    postfix_user_lookup = next(
        task
        for task in postfix_task_list
        if task.get("ansible.builtin.command", {}).get("argv", [None])[0] == "getent"
    )
    postfix_map_acl_index = next(
        index
        for index, task in enumerate(postfix_task_list)
        if "setfacl" in task.get("ansible.builtin.command", {}).get("argv", [])
        and "virtual" in " ".join(task["ansible.builtin.command"]["argv"])
    )
    postfix_user_index = next(
        index
        for index, task in enumerate(postfix_task_list)
        if task.get("ansible.builtin.user", {}).get("name")
        == "{{ postfix_filter_user }}"
    )
    assert (
        "a+ /run/lock/m2s-mail-map.lock - - - - g:{{ postfix_filter_group }}:r--"
        in postfix_tasks
    )
    assert "- acl" in postfix_tasks
    assert postfix_map_acl_index < postfix_user_index
    assert "postfix_filter_group_defer_migration" in postfix_user_task["group"]
    assert postfix_user_task["append"] is False
    assert postfix_user_lookup["check_mode"] is False
    assert "- acl" in sync_tasks
    assert "postfix_filter_group_defer_migration: true" in mail_server_playbook
    assert "postfix_filter_group_defer_migration: true" in single_host_playbook
    assert "postfix_filter_group_defer_migration: true" in gcp_mail_playbook
    assert "m2s_mail_sync_enabled:" in single_host_playbook
    assert "m2s_mail_sync_enabled:" in gcp_mail_playbook
    assert "postfix_filter_group" in sync_defaults
    assert "setfacl" in sync_template
    assert "SYNC_MIGRATION_GATE_FILE" in sync_template
    assert "SYNC_LOCK_FILE" in sync_template
    assert "SYNC_MIGRATION_LEASE_SECONDS" in sync_template
    assert "SYNC_ENABLED = {{ m2s_mail_sync_enabled | bool }}" in sync_template
    assert (
        "state_lock_file=/run/lock/m2s-mail-sync-migration-state.lock" in sync_launcher
    )
    assert "/run/lock/m2s-mail-sync.lock" in sync_launcher
    assert "/usr/bin/flock -n 8" in sync_launcher
    assert "m2s_sync_migration_lease_seconds" in sync_defaults
    rendered_launcher = (
        Environment()
        .from_string(sync_launcher)
        .render(
            m2s_sync_dir="/opt/m2s-mail-sync",
            m2s_sync_migration_lease_seconds=3600,
        )
    )
    shell_syntax = subprocess.run(
        ["/bin/sh", "-n"], input=rendered_launcher, text=True, capture_output=True
    )
    assert shell_syntax.returncode == 0, shell_syntax.stderr

    process_pattern = r"(^|[[:space:]])([^[:space:]]*/)?sync-aliases\.py([[:space:]]|$)"
    process_examples = (
        "/usr/bin/python3.12 /opt/m2s-mail-sync/sync-aliases.py\n"
        "python3.14 sync-aliases.py\n"
        "/usr/bin/python3 /opt/m2s-mail-sync/other-script.py\n"
    )
    matched_processes = subprocess.run(
        ["grep", "-E", process_pattern],
        input=process_examples,
        text=True,
        capture_output=True,
        check=False,
    )
    assert matched_processes.stdout.splitlines() == process_examples.splitlines()[:2]

    tasks = yaml.safe_load(sync_tasks)
    migration_task = next(
        task
        for task in tasks
        if "block" in task and task.get("when") == "not ansible_check_mode"
    )
    migration_block = migration_task["block"]
    cron_task = next(
        task
        for task in tasks
        if task.get("ansible.builtin.cron", {}).get("name") == "Sync M2S email aliases"
    )
    assert "sync-aliases-launcher.sh" in cron_task["ansible.builtin.cron"]["job"]
    assert tasks.index(cron_task) < tasks.index(migration_task)
    drain_index = next(
        index
        for index, task in enumerate(migration_block)
        if "flock --wait 300" in task.get("ansible.builtin.command", {}).get("cmd", "")
    )
    install_index = next(
        index
        for index, task in enumerate(migration_block)
        if task.get("ansible.builtin.template", {}).get("src") == "sync-aliases.py.j2"
    )
    map_acl_indexes = [
        index
        for index, task in enumerate(migration_block)
        if "setfacl" in task.get("ansible.builtin.command", {}).get("argv", [])
    ]
    activate_index = next(
        index
        for index, task in enumerate(migration_block)
        if task.get("ansible.builtin.command", {}).get("argv", [None])[0] == "mv"
    )
    account_index = next(
        index
        for index, task in enumerate(migration_block)
        if task.get("ansible.builtin.user", {}).get("name")
        == "{{ postfix_filter_user }}"
    )
    handler_flushes = [
        index
        for index, task in enumerate(migration_block)
        if task.get("ansible.builtin.meta") == "flush_handlers"
    ]
    assert len(map_acl_indexes) == 2
    pgrep_patterns = [
        task["ansible.builtin.command"]["argv"][-1]
        for task in migration_block
        if "pgrep" in task.get("ansible.builtin.command", {}).get("argv", [])
    ]
    assert len(pgrep_patterns) == 2
    assert all("sync-aliases\\.py" in pattern for pattern in pgrep_patterns)
    assert pgrep_patterns[0] == process_pattern
    pgrep_indexes = [
        index
        for index, task in enumerate(migration_block)
        if "pgrep" in task.get("ansible.builtin.command", {}).get("argv", [])
    ]
    assert (
        drain_index
        < pgrep_indexes[0]
        < install_index
        < map_acl_indexes[0]
        < handler_flushes[0]
        < activate_index
        < pgrep_indexes[1]
        < map_acl_indexes[1]
        < account_index
        < handler_flushes[-1]
    )
    assert not any("ansible.builtin.cron" in task for task in migration_block)

    initial_sync_notice = next(
        task
        for task in tasks
        if "Initial mail sync was deferred"
        in task.get("ansible.builtin.debug", {}).get("msg", "")
    )
    initial_sync_condition = initial_sync_notice["when"]
    condition = Environment(undefined=StrictUndefined).compile_expression(
        initial_sync_condition
    )
    assert condition() is False
    assert condition(m2s_initial_sync={"rc": 1}) is True
    assert any(
        'rm -f "$gate"'
        in task.get("ansible.builtin.command", {}).get("argv", [None] * 5)[4]
        for task in migration_task["rescue"]
    )
    assert "M2S_TRUSTED_SUBMISSION" in rspamd_tasks
    assert "authenticated = yes;" in rspamd_tasks
    assert "inet:127.0.0.1:11332" in master_cf


@pytest.mark.skipif(
    sys.platform != "linux", reason="runs the server's flock and GNU stat commands"
)
def test_mail_sync_migration_lease_has_one_owner(tmp_path):
    tasks = yaml.safe_load(
        (
            _TEMPLATE_PATH.parent.parent.parent / "m2s-mail-sync" / "tasks" / "main.yml"
        ).read_text(encoding="utf-8")
    )
    migration_task = next(
        task
        for task in tasks
        if "block" in task and task.get("when") == "not ansible_check_mode"
    )
    migration_block = migration_task["block"]
    lease_acquire = next(
        task["ansible.builtin.command"]["argv"]
        for task in migration_block
        if task.get("ansible.builtin.command", {}).get("argv", [None])[0]
        == "/usr/bin/flock"
        and "current=$(cat" in task["ansible.builtin.command"]["argv"][4]
    )
    lease_release = next(
        task["ansible.builtin.command"]["argv"]
        for task in migration_task["rescue"]
        if 'rm -f "$gate"'
        in task.get("ansible.builtin.command", {}).get("argv", [None] * 5)[4]
    )
    lease_path = tmp_path / "migration.gate"
    lease_lock_path = tmp_path / "migration.lock"

    def run_lease_acquire(token):
        argv = list(lease_acquire)
        argv[1] = str(lease_lock_path)
        argv[-3] = str(lease_path)
        argv[-2] = token
        argv[-1] = "3600"
        return subprocess.run(argv, capture_output=True, text=True, check=False)

    assert run_lease_acquire("owner-a").returncode == 0
    assert lease_path.read_text().strip() == "owner-a"
    assert run_lease_acquire("owner-b").returncode == 75
    assert lease_path.read_text().strip() == "owner-a"
    expired_at = lease_path.stat().st_mtime - 3601
    os.utime(lease_path, (expired_at, expired_at))
    assert run_lease_acquire("owner-b").returncode == 0
    assert lease_path.read_text().strip() == "owner-b"

    def run_lease_release(token):
        argv = list(lease_release)
        argv[1] = str(lease_lock_path)
        argv[-2] = str(lease_path)
        argv[-1] = token
        return subprocess.run(argv, capture_output=True, text=True, check=False)

    assert run_lease_release("owner-a").returncode == 0
    assert lease_path.exists()
    assert run_lease_release("owner-b").returncode == 0
    assert not lease_path.exists()


def test_submission_requires_tls_for_auth_but_preserves_trusted_submission():
    submission = render_master_cf(postfix_rspamd_enabled=False).split(
        "# Pickup service", 1
    )[0]

    assert "-o smtpd_tls_auth_only=yes" in submission
    assert "-o smtpd_tls_auth_only=no" not in submission
    assert "-o smtpd_client_restrictions=permit_sasl_authenticated,reject" in submission
    assert (
        "-o smtpd_recipient_restrictions=permit_sasl_authenticated,reject" in submission
    )
    assert "-o smtpd_relay_restrictions=permit_sasl_authenticated,reject" in submission
    assert "permit_mynetworks,permit_sasl_authenticated,reject" not in submission


@pytest.mark.parametrize("rspamd_enabled", [True, False])
def test_submission_rspamd_milter_matches_enabled_state(rspamd_enabled):
    submission = render_master_cf(postfix_rspamd_enabled=rspamd_enabled).split(
        "# Pickup service", 1
    )[0]
    milter_line = next(
        line.strip() for line in submission.splitlines() if "-o smtpd_milters=" in line
    )

    expected = "unix:/opendkim/opendkim.sock"
    if rspamd_enabled:
        expected += ",inet:127.0.0.1:11332"
    assert milter_line == f"-o smtpd_milters={expected}"


def test_legacy_outbound_list_header_checks_are_disabled():
    main_cf = _MAIN_CF_TEMPLATE_PATH.read_text(encoding="utf-8")
    postfix_tasks = (_TEMPLATE_PATH.parent.parent / "tasks" / "main.yml").read_text(
        encoding="utf-8"
    )
    assert "smtp_header_checks =" not in main_cf
    assert "state: absent" in postfix_tasks


@pytest.mark.parametrize("prefixes", [["single"], ["club-a", "club-b"]])
@pytest.mark.parametrize("legacy_map", [True, False])
def test_main_cf_supports_only_available_whitelists(prefixes, legacy_map):
    environment = Environment(trim_blocks=True)
    environment.filters["bool"] = bool
    rendered = environment.from_string(_MAIN_CF_TEMPLATE_PATH.read_text()).render(
        club_domains=[{"prefix": prefix} for prefix in prefixes],
        postfix_legacy_whitelist={"stat": {"exists": legacy_map}},
        postfix_config_dir="/etc/postfix",
        postfix_whitelist_dir="/etc/postfix/tenant-whitelists",
        mail_hostname="mail.example.org",
        mail_domain="example.org",
        trusted_relay_ips=[],
        postfix_rspamd_enabled=True,
    )
    lines = rendered.splitlines()
    classes = []
    for prefix in prefixes:
        name = f"whitelist_required_{prefix.replace('-', '_')}"
        classes.append(name)
        assert (
            f"{name} = check_sender_access hash:/etc/postfix/tenant-whitelists/"
            f"{prefix}_whitelist, reject"
        ) in lines
    if legacy_map:
        classes.append("whitelist_required")
        assert (
            "whitelist_required = check_sender_access hash:/etc/postfix/sender_whitelist, reject"
        ) in lines
    else:
        assert not any(line.startswith("whitelist_required =") for line in lines)
    assert f"smtpd_restriction_classes = {', '.join(classes)}" in lines


def load_template_namespace():
    """Load executable Python from the Jinja template for unit testing."""
    source = _TEMPLATE_PATH.read_text(encoding="utf-8")

    # Replace Jinja MAILING_LISTS block with deterministic static test data.
    source, mailing_lists_replacements = re.subn(
        r"MAILING_LISTS\s*=\s*\{\n.*?\n\}",
        """MAILING_LISTS = {
    'members@skylinesoaring.org',
    'members@ssc.manage2soar.com',
    'instructors@skylinesoaring.org',
    'webmaster@skylinesoaring.org',
    'board@skylinesoaring.org',
}""",
        source,
        flags=re.DOTALL,
    )
    assert mailing_lists_replacements == 1, (
        "Failed to replace MAILING_LISTS block in maillist-rewriter template; "
        "template structure may have changed"
    )

    # Avoid filesystem dependency during module import.  The template builds
    # ALL_KNOWN_LISTS from MAILING_LISTS plus aliases read from
    # /etc/postfix/virtual (and filters out ``*-bounces`` delivery aliases);
    # for tests we replace the whole assignment with a static copy of
    # MAILING_LISTS so the module import does not depend on the filesystem.
    source, all_known_lists_replacements = re.subn(
        r"_VIRTUAL_LISTS, _VIRTUAL_FORWARDS, _ = _load_routing_snapshot\(\)\n"
        r"ALL_KNOWN_LISTS, FORWARDING_ALIASES = _routing_sets\(\n"
        r"\s*\(_VIRTUAL_LISTS, _VIRTUAL_FORWARDS, \{\}\)\n\s*\)",
        "ALL_KNOWN_LISTS = MAILING_LISTS.copy()\nFORWARDING_ALIASES = set()",
        source,
        flags=re.DOTALL,
    )
    assert all_known_lists_replacements == 1, (
        "Failed to replace ALL_KNOWN_LISTS initialization in maillist-rewriter "
        "template; template structure may have changed"
    )

    # Use importlib module loading via a temporary file to avoid direct exec usage.
    with tempfile.NamedTemporaryFile(
        mode="w", suffix="_maillist_rewriter_under_test.py", delete=False
    ) as tmp_file:
        tmp_file.write(source)
        tmp_path = Path(tmp_file.name)

    try:
        module_name = f"maillist_rewriter_under_test_{uuid.uuid4().hex}"
        spec = spec_from_file_location(module_name, tmp_path)
        assert spec is not None and spec.loader is not None
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        module.MAP_LOCK_FILE = "/dev/null"
        return cast(dict[str, Any], module.__dict__)
    finally:
        tmp_path.unlink(missing_ok=True)


def get_callable(namespace, name):
    """Return a named callable from dynamic template namespace."""
    return cast(Callable[..., Any], namespace[name])


def test_trusted_closeout_reinjects_only_postfix_expanded_subscriber_addresses():
    ns = load_template_namespace()
    list_address = "members@skylinesoaring.org"
    sender = "noreply@skylinesoaring.org"
    subscribers = ["first@example.invalid", "second@example.invalid"]
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = list_address
    msg.set_content("Closeout notice")
    smtp = Mock()
    smtp_factory = Mock(return_value=smtp)
    # Postfix supplies the original list plus each already-expanded recipient
    # to the trusted filter. Capture the SMTP envelope the filter reinjects.
    ns["smtplib"] = SimpleNamespace(SMTP=smtp_factory, SMTPException=OSError)
    ns["_load_routing_snapshot"] = lambda: ({list_address}, set(), {})
    for subscriber in subscribers:
        ns["sys"] = SimpleNamespace(
            argv=["rewriter", "dummy", sender, list_address, subscriber, "trusted"],
            stdin=SimpleNamespace(buffer=BytesIO(msg.as_bytes())),
            stderr=Mock(),
            exit=sys.exit,
        )
        with pytest.raises(SystemExit) as exited:
            get_callable(ns, "main")()
        assert exited.value.code == 0
    assert [call.args[:2] for call in smtp.sendmail.call_args_list] == [
        (sender, [subscriber]) for subscriber in subscribers
    ]
    assert all(
        call.args == ("127.0.0.1", 10025) for call in smtp_factory.call_args_list
    )


def test_administrative_forward_not_detected_as_list(tmp_path):
    ns = load_template_namespace()
    virtual = tmp_path / "virtual"
    virtual.write_text(
        "test@skylinesoaring.org  inbox@example.com\n"
        "# --- Administrative forwarding aliases ---\n"
        "admin@skylinesoaring.org  inbox@example.com\n"
        "admin-bounces@skylinesoaring.org  inbox@example.com\n"
    )
    load_lists = get_callable(ns, "_load_lists_from_virtual")
    load_forwards = get_callable(ns, "_load_forwarding_aliases_from_virtual")
    assert load_lists(str(virtual)) == {"test@skylinesoaring.org"}
    assert "admin@skylinesoaring.org" in load_forwards(str(virtual))

    ns["FORWARDING_ALIASES"] = {"admin@skylinesoaring.org"}
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "admin@skylinesoaring.org"
    msg.set_content("Body")
    assert (
        get_callable(ns, "detect_original_list")(msg, ["inbox@example.com"])
        == "admin@skylinesoaring.org"
    )

    assert (
        get_callable(ns, "routing_class")("admin@skylinesoaring.org")
        == "forwarding_alias"
    )
    forwarded = get_callable(ns, "rewrite_forward_headers")(
        msg, "admin@skylinesoaring.org"
    )
    assert "admin@skylinesoaring.org" in forwarded["From"]
    assert forwarded["Reply-To"] == "sender@example.com"
    assert forwarded["X-Original-From"] == "sender@example.com"


def test_direct_forward_is_detected_without_being_a_list():
    ns = load_template_namespace()
    msg = EmailMessage()
    msg["X-Original-To"] = "admin@skylinesoaring.org"
    msg["To"] = "preview@example.com"
    msg["From"] = "sender@example.com"
    msg.set_content("Body")

    ns["FORWARDING_ALIASES"] = {"admin@skylinesoaring.org"}
    detect = get_callable(ns, "detect_original_recipient")
    assert detect(msg, ["preview@example.com"]) is None
    assert (
        detect(
            msg,
            ["preview@example.com"],
            trusted_original_recipient="admin@skylinesoaring.org",
        )
        == "admin@skylinesoaring.org"
    )
    assert "admin@skylinesoaring.org" not in ns["ALL_KNOWN_LISTS"]
    assert (
        get_callable(ns, "routing_class")("admin@skylinesoaring.org")
        == "forwarding_alias"
    )
    assert (
        get_callable(ns, "routing_class")("webmaster@skylinesoaring.org")
        == "mailing_list"
    )


def test_spoofed_x_original_to_cannot_select_forwarding_alias():
    ns = load_template_namespace()
    ns["FORWARDING_ALIASES"] = {"admin@skylinesoaring.org"}
    msg = EmailMessage()
    msg["From"] = "attacker@example.net"
    msg["To"] = "public@example.com"
    msg["X-Original-To"] = "admin@skylinesoaring.org"
    msg.set_content("Body")

    assert (
        get_callable(ns, "detect_original_recipient")(
            msg,
            ["public@example.com"],
            trusted_original_recipient="unmapped@example.com",
        )
        is None
    )


def test_forward_headers_use_verified_alias_and_preserve_reply_target():
    ns = load_template_namespace()
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.com>"
    msg["Reply-To"] = "replies@example.com"
    msg["To"] = "preview@example.com"
    msg.set_content("Body")

    forwarded = get_callable(ns, "rewrite_forward_headers")(
        msg, "admin@skylinesoaring.org"
    )
    assert forwarded["From"] == "Sender via admin <admin@skylinesoaring.org>"
    assert forwarded["Reply-To"] == "replies@example.com"
    assert forwarded["X-Original-From"] == "Sender <sender@example.com>"


def test_forward_headers_do_not_create_empty_reply_to():
    ns = load_template_namespace()
    msg = EmailMessage()
    msg["To"] = "preview@example.com"
    msg.set_content("System-generated message")

    forwarded = get_callable(ns, "rewrite_forward_headers")(
        msg, "admin@skylinesoaring.org"
    )
    assert forwarded["From"] == "admin <admin@skylinesoaring.org>"
    assert "Reply-To" not in forwarded
    assert "X-Original-From" not in forwarded


def test_forward_shadowing_legacy_list_is_not_treated_as_list():
    ns = load_template_namespace()
    ns["FORWARDING_ALIASES"] = {"webmaster@skylinesoaring.org"}
    ns["ALL_KNOWN_LISTS"] = ns["MAILING_LISTS"] - ns["FORWARDING_ALIASES"]
    msg = EmailMessage()
    msg["To"] = "webmaster@skylinesoaring.org"
    msg["From"] = "sender@example.com"
    msg.set_content("Body")
    assert (
        get_callable(ns, "detect_original_list")(msg, ["preview@gmail.com"])
        == "webmaster@skylinesoaring.org"
    )


def test_bounce_to_shared_dev_inbox_is_not_rewritten_as_list():
    ns = load_template_namespace()
    msg = EmailMessage()
    msg["To"] = "admin-bounces@skylinesoaring.org"
    msg["From"] = "mailer-daemon@example.com"
    msg.set_content("Bounce")
    assert get_callable(ns, "detect_original_list")(msg, ["preview@gmail.com"]) is None


def test_to_header_detection():
    """List in To header is detected by production logic."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "webmaster@skylinesoaring.org"
    msg["Subject"] = "Test email to list"
    msg.set_content("Body")

    original_to = detect_original_list(msg, ["webmaster@skylinesoaring.org"])
    assert original_to == "webmaster@skylinesoaring.org"


def test_to_header_detection_with_multiple_addresses_list_not_first():
    """List in multi-address To is detected even when not first."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = (
        '"Doe, Jane" <jane@example.com>, '
        '"Club Webmaster" <webmaster@skylinesoaring.org>'
    )
    msg["Subject"] = "Test multi-address To"
    msg.set_content("Body")

    original_to = detect_original_list(
        msg,
        ["jane@example.com", "webmaster@skylinesoaring.org"],
    )
    assert original_to == "webmaster@skylinesoaring.org"


def test_cc_header_detection():
    """List in Cc header is detected by production logic."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "someone@example.com"
    msg["Cc"] = "webmaster@skylinesoaring.org"
    msg["Subject"] = "Test email"
    msg.set_content("Body")

    original_to = detect_original_list(msg, ["someone@example.com"])
    assert original_to == "webmaster@skylinesoaring.org"


def test_bcc_envelope_detection():
    """List in envelope recipients is detected for BCC."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "user@example.com"
    msg["Subject"] = "Test email with BCC"
    msg.set_content("Body")

    recipients = ["user@example.com", "webmaster@skylinesoaring.org"]
    original_to = detect_original_list(msg, recipients)

    assert original_to == "webmaster@skylinesoaring.org"


def test_header_rewriting_with_bcc():
    """Header rewrite function from template preserves expected behavior."""
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    msg["From"] = "John Doe <john@example.com>"
    msg["To"] = "john@example.com"
    msg["Subject"] = "Test email"
    msg.set_content("Body")

    rewrite_headers(msg, "webmaster@skylinesoaring.org")

    assert "webmaster-bounces@skylinesoaring.org" in msg["From"]
    assert "John Doe via Webmaster" in msg["From"]
    assert "john@example.com" in msg["Reply-To"]
    assert msg["List-Post"] == "<mailto:webmaster@skylinesoaring.org>"
    assert msg["List-Id"] == "Webmaster <webmaster.skylinesoaring.org>"
    assert msg["Precedence"] == "list"


def test_reverse_lookup_subset_match_for_bcc_plus_direct_recipient():
    """Fallback reverse lookup handles expanded list members + extra recipient."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "user@skylinesoaring.org"
    msg["Subject"] = "Test email"
    msg.set_content("Body")

    # Simulate post-expansion recipients: list members plus direct To-self recipient.
    recipients = ["member1@example.com", "member2@example.com", "user@example.com"]

    virtual_content = (
        "members@skylinesoaring.org member1@example.com,member2@example.com\n"
        "webmaster@skylinesoaring.org admin@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, recipients)

    assert original_to == "members@skylinesoaring.org"


def test_subset_match_does_not_trigger_for_non_list_direct_group_email():
    """Subset overlap alone should not classify direct group email as list traffic."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "friend@external.example"
    msg["Subject"] = "Direct group email"
    msg.set_content("Body")

    # Looks like board recipients plus an extra direct recipient.
    recipients = ["board1@example.com", "board2@example.com", "friend@external.example"]

    virtual_content = "board@skylinesoaring.org board1@example.com,board2@example.com\n"

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, recipients)

    assert original_to is None


def test_reverse_lookup_prefers_most_specific_subset_match_deterministically():
    """Overlapping subset candidates choose the largest alias set consistently."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = "user@skylinesoaring.org"
    msg["Subject"] = "Test email"
    msg.set_content("Body")

    # Incoming recipients include a small list (board) and larger list (members).
    recipients = [
        "board1@example.com",
        "board2@example.com",
        "member3@example.com",
        "member4@example.com",
        "user@example.com",
    ]

    virtual_content = (
        "board@skylinesoaring.org board1@example.com,board2@example.com\n"
        "members@skylinesoaring.org board1@example.com,board2@example.com,member3@example.com,member4@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, recipients)

    assert original_to == "members@skylinesoaring.org"


def test_reverse_lookup_domain_preference_is_case_insensitive():
    """Mixed-case To domain still applies preferred-domain filtering."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = '"Pilot" <pilot@SSC.MANAGE2SOAR.COM>'
    msg["Subject"] = "Test domain preference"
    msg.set_content("Body")

    recipients = ["member1@example.com", "member2@example.com"]

    virtual_content = (
        "members@skylinesoaring.org member1@example.com,member2@example.com\n"
        "members@ssc.manage2soar.com member1@example.com,member2@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, recipients)

    assert original_to == "members@ssc.manage2soar.com"


def test_reverse_lookup_uses_exact_alias_token_not_prefix_match():
    """Exact alias key matching avoids members vs members-ops collisions."""
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "user@example.com"
    msg["To"] = '"Pilot" <pilot@skylinesoaring.org>'
    msg["Subject"] = "Test alias exact matching"
    msg.set_content("Body")

    recipients = [
        "member1@example.com",
        "member2@example.com",
        "pilot@skylinesoaring.org",
    ]

    virtual_content = (
        "members-ops@skylinesoaring.org member1@example.com,member2@example.com\n"
        "members@skylinesoaring.org member1@example.com,member2@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, recipients)

    assert original_to == "members@skylinesoaring.org"


def test_rewrite_headers_skips_exact_noreply_at_list_domain_for_trusted_submission():
    """Trusted submission may preserve the exact automated sender (issue #846).

    When Django sends a notification from noreply@skylinesoaring.org to
    board@skylinesoaring.org the envelope sender matches the narrow passthrough
    condition (noreply@skylinesoaring.org == noreply@skylinesoaring.org) and the
    headers must not be rewritten. Public SMTP is tested separately and must
    still rewrite this spoofable envelope sender.
    """
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    msg["From"] = "noreply@skylinesoaring.org"
    msg["To"] = "board@skylinesoaring.org"
    msg["Subject"] = "Automated notification"
    msg.set_content("Notification body")

    result = rewrite_headers(
        msg,
        "board@skylinesoaring.org",
        envelope_sender="noreply@skylinesoaring.org",
        allow_passthrough=True,
    )

    # From header must be unchanged
    assert result["From"] == "noreply@skylinesoaring.org"
    # No Reply-To should be injected for automated messages
    assert result["Reply-To"] is None


def test_rewrite_headers_rewrites_noreply_sender_from_public_smtp():
    """Public port-25 traffic cannot spoof the trusted noreply passthrough."""
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    msg["From"] = "noreply@skylinesoaring.org"
    msg["To"] = "board@skylinesoaring.org"
    msg.set_content("Spoofed notification")

    result = rewrite_headers(
        msg,
        "board@skylinesoaring.org",
        envelope_sender="noreply@skylinesoaring.org",
        allow_passthrough=False,
    )

    assert "board-bounces@skylinesoaring.org" in result["From"]
    assert result["Reply-To"] is not None


def test_rewrite_headers_rewrites_noreply_sender_from_different_domain():
    """A noreply sender on a *different* domain than the list is still rewritten.

    The passthrough is intentionally narrow: only noreply@<list_domain> is exempt.
    If the application sends from noreply@manage2soar.com to a list on
    ssc.manage2soar.com the envelope sender does not match noreply@ssc.manage2soar.com,
    so Mailman-style rewriting must still occur.
    """
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    msg["From"] = "noreply@manage2soar.com"
    msg["To"] = "board@ssc.manage2soar.com"
    msg["Subject"] = "Cross-domain notification"
    msg.set_content("Notification body")

    result = rewrite_headers(
        msg, "board@ssc.manage2soar.com", envelope_sender="noreply@manage2soar.com"
    )

    # Cross-domain noreply must be rewritten — the envelope sender is not the
    # list's own noreply address.
    assert "board-bounces@ssc.manage2soar.com" in result["From"]
    assert result["Reply-To"] is not None


def test_rewrite_headers_still_rewrites_external_sender():
    """External senders to a list are still rewritten normally (regression guard)."""
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    msg["From"] = "John Doe <john@gmail.com>"
    msg["To"] = "board@skylinesoaring.org"
    msg["Subject"] = "External post to list"
    msg.set_content("External body")

    result = rewrite_headers(
        msg, "board@skylinesoaring.org", envelope_sender="john@gmail.com"
    )

    assert "board-bounces@skylinesoaring.org" in result["From"]
    assert "John Doe via Board" in result["From"]
    assert "john@gmail.com" in result["Reply-To"]


def test_rewrite_headers_external_spoofed_from_cannot_bypass_rewriting():
    """An external sender cannot bypass rewriting by spoofing a same-domain From header.

    If the SMTP envelope sender (john@gmail.com) is external, the message must be
    rewritten even if the From header claims to be noreply@skylinesoaring.org.
    Without using envelope_sender the previous From-header guard was bypassable.
    """
    ns = load_template_namespace()
    rewrite_headers = get_callable(ns, "rewrite_headers")

    msg = EmailMessage()
    # Attacker spoofs From to look like internal noreply
    msg["From"] = "noreply@skylinesoaring.org"
    msg["To"] = "board@skylinesoaring.org"
    msg["Subject"] = "Spoofed automated-looking post"
    msg.set_content("Spam body")

    # But the SMTP envelope sender is their real external address
    result = rewrite_headers(
        msg, "board@skylinesoaring.org", envelope_sender="attacker@gmail.com"
    )

    # Must be rewritten — the envelope sender is external
    assert "board-bounces@skylinesoaring.org" in result["From"]


def test_is_bounces_alias_classifies_bounces_delivery_aliases():
    """_is_bounces_alias identifies list -bounces delivery aliases (issue #1038).

    m2s-mail-sync writes a ``{list}-bounces@{domain} -> admin`` delivery alias
    into /etc/postfix/virtual for every list.  These are bounce delivery
    aliases, not user-facing lists, so they must be recognized and excluded
    from list detection.
    """
    ns = load_template_namespace()
    is_bounces_alias = get_callable(ns, "_is_bounces_alias")

    assert is_bounces_alias("board-bounces@skylinesoaring.org") is True
    assert is_bounces_alias("members-bounces@ssc.manage2soar.com") is True
    # Ordinary user-facing lists are NOT bounces aliases.
    assert is_bounces_alias("board@skylinesoaring.org") is False
    assert is_bounces_alias("members@skylinesoaring.org") is False
    # A plain address with no local/domain boundary must not crash.
    assert is_bounces_alias("bounces") is False
    assert is_bounces_alias("board-bounces") is True


def test_all_known_lists_excludes_bounces_delivery_aliases():
    """ALL_KNOWN_LISTS must not contain any ``*-bounces`` delivery aliases.

    This is the direct guard behind the issue #1038 fix: if a ``-bounces``
    delivery alias leaked into the known-lists set, an outbound email addressed
    to its delivery target (e.g. the club admin) would be false-positively
    detected as "list traffic" and rewritten to a doubled -bounces sender.
    """
    ns = load_template_namespace()

    # Simulate a /etc/postfix/virtual file that includes a -bounces delivery
    # alias alongside a real list, then rebuild the known-lists set the same
    # way the template does.
    virtual_content = (
        "board@skylinesoaring.org board1@example.com,board2@example.com\n"
        "board-bounces@skylinesoaring.org admin@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        load_lists = get_callable(ns, "_load_lists_from_virtual")
        is_bounces = get_callable(ns, "_is_bounces_alias")
        combined = {
            addr
            for addr in (ns["MAILING_LISTS"] | load_lists())
            if not is_bounces(addr)
        }

    assert "board-bounces@skylinesoaring.org" not in combined
    assert "board@skylinesoaring.org" in combined


def test_email_to_bounces_delivery_target_is_not_detected_as_list():
    """An outbound email to a list's bounces delivery target passes through.

    Regression test for issue #1038: m2s-mail-sync writes
    ``board-bounces@skylinesoaring.org -> admin@example.com`` into
    /etc/postfix/virtual.  Before the fix, that alias was loaded into
    ALL_KNOWN_LISTS, so an application email addressed to admin@example.com
    was exact-matched to the ``board-bounces`` alias and rewritten to a
    doubled ``board-bounces-bounces@skylinesoaring.org`` From header.

    After the fix, the ``-bounces`` alias is excluded from list detection, so
    no list is detected and the email is treated as a transactional message
    (detect_original_list returns None -> passthrough, no From rewrite).
    """
    ns = load_template_namespace()
    detect_original_list = get_callable(ns, "detect_original_list")

    msg = EmailMessage()
    msg["From"] = "Manage2Soar <noreply@manage2soar.com>"
    msg["To"] = "admin@example.com"
    msg["Subject"] = "Pre-Ops Report"
    msg.set_content("Body")

    virtual_content = (
        "board@skylinesoaring.org board1@example.com,board2@example.com\n"
        "board-bounces@skylinesoaring.org admin@example.com\n"
    )

    with patch("builtins.open", mock_open(read_data=virtual_content)):
        original_to = detect_original_list(msg, ["admin@example.com"])

    # No list should be detected for the bounces alias's delivery target.
    assert original_to is None
