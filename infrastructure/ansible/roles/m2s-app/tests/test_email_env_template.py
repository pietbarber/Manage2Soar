"""Exercise SMTP routing with legacy external-provider inventory overrides."""

from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from jinja2 import Environment

to_bool = pytest.importorskip("ansible.plugins.filter.core").to_bool
intersect = pytest.importorskip("ansible.plugins.filter.mathstuff").intersect


@pytest.mark.parametrize("list_submission", [True, False, "true", "false"])
def test_smtp_route_and_credentials_match_mail_server_mode(list_submission):
    external_host = "smtp.example.invalid"
    fixture_password = uuid4().hex
    env = Environment()
    env.filters["bool"] = to_bool
    template = env.from_string(
        (Path(__file__).parents[1] / "templates/env.j2").read_text()
    )
    rendered = template.render(
        mail_server_enabled=True,
        mail_server_receive_enabled=True,
        m2s_use_local_list_submission=True,
        m2s_stage_mail_environment=list_submission,
        m2s_email_backend="django.core.mail.backends.smtp.EmailBackend",
        m2s_email_host=external_host,
        m2s_email_port=2525,
        m2s_email_use_tls=False,
        m2s_email_timeout=20,
        mail_domain="club.example.org",
        vault_email_host_user="external-user",
        vault_email_host_password=fixture_password,
        m2s_local_submission_password="local-fixture",
        m2s_google_oauth_enabled=False,
        m2s_extra_env_vars={},
    )
    settings = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if line.startswith("EMAIL_")
    )
    assert settings["EMAIL_TIMEOUT"] == "20"
    if to_bool(list_submission):
        assert settings["EMAIL_HOST_PASSWORD"] == "local-fixture"
        assert settings["EMAIL_HOST"] == "127.0.0.1"
        assert settings["EMAIL_PORT"] == "10026"
        assert settings["EMAIL_USE_TLS"] == "false"
        assert settings["EMAIL_HOST_USER"] == "m2s-app@club.example.org"
    else:
        assert settings["EMAIL_HOST_PASSWORD"] == fixture_password
        assert settings["EMAIL_HOST"] == external_host
        assert settings["EMAIL_PORT"] == "2525"
        assert settings["EMAIL_USE_TLS"] == "false"
        assert settings["EMAIL_HOST_USER"] == "external-user"


@pytest.mark.parametrize(
    "key",
    [
        "EMAIL_HOST",
        "EMAIL_PORT",
        "EMAIL_USE_TLS",
        "EMAIL_USE_SSL",
        "EMAIL_HOST_USER",
        "EMAIL_HOST_PASSWORD",
        "UNRELATED",
    ],
)
def test_managed_mail_rejects_extra_environment_connection_overrides(key):
    tasks = yaml.safe_load((Path(__file__).parents[1] / "tasks/main.yml").read_text())
    guard = tasks[0]
    env = Environment()
    env.filters.update(bool=to_bool, intersect=lambda a, b: intersect(env, a, b))
    assert env.compile_expression(guard["when"])(m2s_stage_mail_environment=True)
    assert not env.compile_expression(guard["when"])(m2s_stage_mail_environment=False)
    assert env.compile_expression(guard["ansible.builtin.assert"]["that"][0])(
        m2s_extra_env_vars={key: "override"}
    ) == (key == "UNRELATED")


@pytest.mark.parametrize("rspamd", [True, False])
def test_local_listener_requires_auth_and_uses_trusted_filter(rspamd):
    postfix = Path(__file__).parents[2] / "postfix"
    env = Environment()
    env.filters["bool"] = to_bool
    template = env.from_string((postfix / "templates/master.cf.j2").read_text())
    rendered = template.render(
        postfix_local_submission_enabled=True, postfix_rspamd_enabled=rspamd
    )
    local = rendered.split("127.0.0.1:10026 inet", 1)[1].split("# Pickup service", 1)[0]
    for restriction in ("client", "relay"):
        assert (
            f"smtpd_{restriction}_restrictions=permit_sasl_authenticated,reject"
            in local
        )
    assert (
        "smtpd_recipient_restrictions=reject_unlisted_recipient,permit_sasl_authenticated,reject"
        in local
    )
    assert "smtpd_reject_unlisted_recipient=yes" in local
    assert "unknown_virtual_alias_reject_code=450" in local
    assert "unknown_local_recipient_reject_code=450" in local
    assert "smtpd_tls_security_level=none" in local
    assert "smtpd_sasl_auth_enable=yes" in local
    assert "milter_macro_daemon_name=ORIGINATING" in local
    assert "content_filter=maillist-rewriter-submission:dummy" in local
    assert ("inet:127.0.0.1:11332" in local) == rspamd
    assert "10026" not in template.render(postfix_rspamd_enabled=rspamd)
    public = rendered.split("submission inet", 1)[1].split("# Same-host", 1)[0]
    assert "smtpd_tls_auth_only=yes" in public
    assert "smtpd_tls_auth_only=no" not in public
    assert "unknown_virtual_alias_reject_code=450" not in public


@pytest.mark.parametrize("explicit", [True, False])
def test_relay_credentials_use_vault_defaults_and_allow_overrides(explicit):
    postfix = Path(__file__).parents[2] / "postfix"
    defaults = yaml.safe_load((postfix / "defaults/main.yml").read_text())
    env = Environment()
    vault_password = uuid4().hex
    override_password = uuid4().hex
    variables = dict(
        vault_smtp_relay_username="provider-user",
        vault_smtp_relay_password=vault_password,
    )
    for key in ("smtp_relay_username", "smtp_relay_password"):
        variables[key] = env.from_string(defaults[key]).render(variables)
    if explicit:
        variables.update(
            smtp_relay_username="override-user", smtp_relay_password=override_password
        )
    rendered = env.from_string(
        (postfix / "templates/sasl_passwd.j2").read_text()
    ).render(variables, smtp_relay_host="smtp.example.invalid", smtp_relay_port=2525)
    expected = (
        f"override-user:{override_password}"
        if explicit
        else f"provider-user:{vault_password}"
    )
    assert f"[smtp.example.invalid]:2525 {expected}" in rendered


def test_inbound_list_cutover_requires_a_relay_or_explicit_direct_delivery():
    role = Path(__file__).parents[1]
    playbook = yaml.safe_load(
        (role.parents[1] / "playbooks/single-host.yml").read_text()
    )[0]
    defaults = yaml.safe_load((role / "defaults/main.yml").read_text())
    relay = next(
        task
        for task in playbook["pre_tasks"]
        if task["name"]
        == "Require an explicit relay decision for an external SMTP cutover"
    )
    env = Environment()
    env.filters["bool"] = to_bool
    use_local = env.from_string(defaults["m2s_use_local_list_submission"])
    assert (
        use_local.render(mail_server_enabled=True, mail_server_receive_enabled=False)
        == "False"
    )
    assert (
        use_local.render(mail_server_enabled=True, mail_server_receive_enabled=True)
        == "True"
    )
    host = env.from_string(relay["vars"]["active_host"])
    assert (
        host.render(
            m2s_active_smtp_host={"stdout": "smtp.example.invalid"},
            m2s_email_host="localhost",
        )
        == "smtp.example.invalid"
    )
    assert (
        host.render(m2s_active_smtp_host={"stdout": ""}, m2s_email_host="localhost")
        == "localhost"
    )
    decision = env.compile_expression(relay["ansible.builtin.assert"]["that"])
    assert not decision(m2s_allow_direct_mail_delivery=False)
    assert decision(
        smtp_relay_host="relay.example.invalid", m2s_allow_direct_mail_delivery=False
    )
    assert decision(m2s_allow_direct_mail_delivery=True)

    outbound = next(
        task
        for task in playbook["pre_tasks"]
        if task["name"] == "Require outbound relay credentials before the SMTP cutover"
    )
    credentials = outbound["ansible.builtin.assert"]["that"]
    for variables, valid in (
        ({}, False),
        (
            {"vault_smtp_relay_username": "relay", "vault_smtp_relay_password": " "},
            False,
        ),
        (
            {
                "vault_smtp_relay_username": "relay",
                "vault_smtp_relay_password": uuid4().hex,
            },
            True,
        ),
        (
            {
                "smtp_relay_username": "",
                "vault_smtp_relay_username": "relay",
                "smtp_relay_password": uuid4().hex,
            },
            False,
        ),
    ):
        assert (
            all(env.compile_expression(check)(variables) for check in credentials)
            is valid
        )

    credential_check = next(
        task
        for task in playbook["pre_tasks"]
        if task["name"]
        == "Require authenticated SMTP credentials for trusted Django submission"
    )
    vault_example = role.parents[1] / "group_vars/single_host.vault.yml.example"
    sample = next(
        line.removeprefix("# ")
        for line in vault_example.read_text().splitlines()
        if line.startswith("# vault_local_submission_password:")
    )
    assert (
        len(
            [
                line
                for line in vault_example.read_text().splitlines()
                if line.removeprefix("# ").startswith(
                    "vault_local_submission_password:"
                )
            ]
        )
        == 1
    )
    ansible_tests = pytest.importorskip("ansible.plugins.test.core")
    env.tests["match"] = ansible_tests.match
    for value, allowed in (
        (yaml.safe_load(sample), False),
        ({"vault_email_host_password": uuid4().hex}, True),
    ):
        value["m2s_local_submission_password"] = env.from_string(
            defaults["m2s_local_submission_password"]
        ).render(value)
        assert (
            all(
                env.compile_expression(check)(value)
                for check in credential_check["ansible.builtin.assert"]["that"]
            )
            is allowed
        )


@pytest.mark.parametrize(
    "local_host,external_user,password_key,uses_local_auth",
    [
        (False, {}, "vault_email_host_password", True),
        (False, {}, "vault_local_submission_password", True),
        (False, {"vault_email_host_user": " "}, "vault_email_host_password", True),
        (
            False,
            {"vault_email_host_user": "external-user"},
            "vault_email_host_password",
            False,
        ),
        (
            True,
            {"vault_email_host_user": "external-user"},
            "vault_local_submission_password",
            True,
        ),
    ],
)
def test_existing_local_postfix_credentials_work_with_custom_dns_name(
    local_host, external_user, password_key, uses_local_auth
):
    role = Path(__file__).parents[1]
    defaults = yaml.safe_load((role / "defaults/main.yml").read_text())
    env = Environment()
    env.filters["bool"] = to_bool
    password = uuid4().hex
    variables = {
        "mail_server_enabled": True,
        "m2s_smtp_host_is_local": local_host,
        password_key: password,
        "m2s_email_host": "custom.example.org",
        "m2s_email_port": 587,
        "mail_domain": "example.org",
        "m2s_extra_env_vars": {},
        **external_user,
    }
    variables["m2s_django_uses_postfix_auth"] = to_bool(
        env.from_string(defaults["m2s_django_uses_postfix_auth"]).render(variables)
    )
    assert variables["m2s_django_uses_postfix_auth"] is uses_local_auth
    variables["m2s_local_submission_password"] = env.from_string(
        defaults["m2s_local_submission_password"]
    ).render(variables)
    rendered = env.from_string((role / "templates/env.j2").read_text()).render(
        variables
    )
    assert "EMAIL_HOST=custom.example.org" in rendered
    expected = "m2s-app@example.org" if uses_local_auth else "external-user"
    assert f"EMAIL_HOST_USER={expected}\n" in rendered
    assert f"EMAIL_HOST_PASSWORD={password}\n" in rendered
