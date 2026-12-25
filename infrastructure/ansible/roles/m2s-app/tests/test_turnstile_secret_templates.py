"""Deployment-secret isolation tests for the Turnstile secret plumbing.

Issue #1099. Renders the Ansible templates with dummy vault values (never
real secrets) and proves each deployment receives only its own secret, and
that a tenant without the vault variable never receives the env entry at all.
"""

from pathlib import Path

import pytest
import yaml
from jinja2 import Environment

to_bool = pytest.importorskip("ansible.plugins.filter.core").to_bool

ROLE = Path(__file__).parents[1]
GKE_ROLE = ROLE.parent / "gke-deploy"


def _render_env(**extra):
    env = Environment()
    env.filters["bool"] = to_bool
    template = env.from_string((ROLE / "templates/env.j2").read_text())
    return template.render(
        mail_server_enabled=True,
        mail_server_receive_enabled=True,
        m2s_use_local_list_submission=True,
        m2s_stage_mail_environment=True,
        m2s_email_backend="django.core.mail.backends.smtp.EmailBackend",
        m2s_email_host="smtp.example.invalid",
        m2s_email_port=2525,
        m2s_email_use_tls=False,
        m2s_email_timeout=20,
        mail_domain="club.example.org",
        vault_email_host_user="external-user",
        vault_email_host_password="fixture-password",
        m2s_local_submission_password="local-fixture",
        m2s_google_oauth_enabled=False,
        m2s_extra_env_vars={},
        **extra,
    )


def test_env_template_renders_each_deployment_own_turnstile_secret():
    rendered_a = _render_env(vault_cloudflare_turnstile_secret_key="dummy-secret-a")
    rendered_b = _render_env(vault_cloudflare_turnstile_secret_key="dummy-secret-b")

    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY=dummy-secret-a\n" in rendered_a
    assert "dummy-secret-b" not in rendered_a
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY=dummy-secret-b\n" in rendered_b
    assert "dummy-secret-a" not in rendered_b


def test_env_template_emits_empty_turnstile_secret_when_unset():
    # The single-host .env always carries the key, empty when the vault
    # variable is absent -- Django reads an unset secret as "not configured".
    rendered = _render_env()
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY=\n" in rendered


def _render_k8s_secrets(**extra):
    env = Environment()
    env.filters["bool"] = to_bool
    # The header falls back to lookup('pipe', ...), which plain jinja2 does
    # not provide; supply a harmless global so the template can render.
    env.globals["lookup"] = lambda *args, **kwargs: "1970-01-01T00:00:00Z"
    template = env.from_string((GKE_ROLE / "templates/k8s-secrets.yml.j2").read_text())
    return template.render(
        ansible_date_time={"iso8601": "2026-01-01T00:00:00Z"},
        gke_club_prefix="testclub",
        mail_domain="club.example.org",
        **extra,
    )


def test_k8s_secrets_emits_turnstile_secret_only_when_defined():
    rendered = _render_k8s_secrets(
        vault_cloudflare_turnstile_secret_key="dummy-secret-k8s"
    )
    data = yaml.safe_load(rendered)["stringData"]
    assert data["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-k8s"

    # Without the vault variable the key is absent entirely -- the guarded
    # block emits nothing, not even an empty entry.
    without = yaml.safe_load(_render_k8s_secrets())["stringData"]
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY" not in without


def test_k8s_secrets_isolate_tenants():
    tenant_a = yaml.safe_load(
        _render_k8s_secrets(vault_cloudflare_turnstile_secret_key="dummy-secret-a")
    )["stringData"]
    tenant_b = yaml.safe_load(
        _render_k8s_secrets(vault_cloudflare_turnstile_secret_key="dummy-secret-b")
    )["stringData"]
    assert tenant_a["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-a"
    assert tenant_b["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-b"
    assert "dummy-secret-b" not in _render_k8s_secrets(
        vault_cloudflare_turnstile_secret_key="dummy-secret-a"
    )
    assert "dummy-secret-a" not in _render_k8s_secrets(
        vault_cloudflare_turnstile_secret_key="dummy-secret-b"
    )


def test_env_template_renders_each_deployment_own_encryption_key():
    rendered_a = _render_env(vault_turnstile_encryption_key="dummy-encryption-key-a")
    rendered_b = _render_env(vault_turnstile_encryption_key="dummy-encryption-key-b")

    assert "TURNSTILE_SECRET_ENCRYPTION_KEY=dummy-encryption-key-a\n" in rendered_a
    assert "dummy-encryption-key-a" not in rendered_b
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY=dummy-encryption-key-b\n" in rendered_b
    assert "dummy-encryption-key-b" not in rendered_a


def test_env_template_emits_empty_encryption_key_when_unset():
    # The single-host .env always carries the entry, empty when the vault
    # variable is absent -- Django reads an unset key as "not configured" and
    # the credential flow fails closed.
    rendered = _render_env()
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY=\n" in rendered


def test_k8s_secrets_emits_encryption_key_only_when_defined():
    rendered = _render_k8s_secrets(vault_turnstile_encryption_key="dummy-key-k8s")
    data = yaml.safe_load(rendered)["stringData"]
    assert data["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-k8s"

    # Without the vault variable the entry is absent entirely -- the guarded
    # block emits nothing, not even an empty value.
    without = yaml.safe_load(_render_k8s_secrets())["stringData"]
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY" not in without


def test_k8s_secrets_isolate_encryption_keys():
    deployment_a = yaml.safe_load(
        _render_k8s_secrets(vault_turnstile_encryption_key="dummy-key-a")
    )["stringData"]
    deployment_b = yaml.safe_load(
        _render_k8s_secrets(vault_turnstile_encryption_key="dummy-key-b")
    )["stringData"]
    assert deployment_a["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-a"
    assert deployment_b["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-b"
    assert "dummy-key-b" not in _render_k8s_secrets(
        vault_turnstile_encryption_key="dummy-key-a"
    )
    assert "dummy-key-a" not in _render_k8s_secrets(
        vault_turnstile_encryption_key="dummy-key-b"
    )


def _render_k8s_secrets_multi_tenant(club_prefix, vault_vars):
    # Render ONE tenant of a SHARED multi-tenant inventory: both tenants are
    # present in gke_tenants and every render sees the same global vault
    # variables, so only tenant-suffixed lookups can separate the clubs.
    # (The single-tenant _render_k8s_secrets helper changes the global input
    # between renders and therefore cannot catch shared-inventory wiring
    # bugs like reading the global Turnstile key for every tenant.)
    env = Environment()
    env.filters["bool"] = to_bool
    vault = dict(vault_vars)

    def fake_lookup(terminology, name, **kwargs):
        if terminology == "vars":
            return vault.get(name, kwargs.get("default"))
        # e.g. the header's lookup('pipe', 'date ...') fallback.
        return "1970-01-01T00:00:00Z"

    env.globals["lookup"] = fake_lookup
    template = env.from_string((GKE_ROLE / "templates/k8s-secrets.yml.j2").read_text())
    return template.render(
        ansible_date_time={"iso8601": "2026-01-01T00:00:00Z"},
        gke_multi_tenant=True,
        gke_tenants=[
            {"prefix": "ssc", "name": "SSC"},
            {"prefix": "masa", "name": "MASA"},
        ],
        gke_club_prefix=club_prefix,
        mail_domain="club.example.org",
    )


def test_k8s_secrets_multi_tenant_turnstile_keys_are_per_tenant():
    # Regression (review of c632cd03): the tenant loop in gcp-app-deploy.yml
    # sets the namespace/prefix but the same global Turnstile variables were
    # read on every iteration, so all clubs received the same encryption
    # key. With one shared inventory and distinct suffixed keys, each tenant
    # must receive only its own values -- and never the unsuffixed globals.
    vault = {
        "vault_turnstile_encryption_key_ssc": "dummy-key-for-ssc",
        "vault_turnstile_encryption_key_masa": "dummy-key-for-masa",
        "vault_cloudflare_turnstile_secret_key_ssc": "dummy-secret-for-ssc",
        "vault_cloudflare_turnstile_secret_key_masa": "dummy-secret-for-masa",
        "vault_django_secret_key": "dummy-global-django-key",
        # Shared globals a fallback bug would pick up:
        "vault_turnstile_encryption_key": "dummy-global-turnstile-key",
        "vault_cloudflare_turnstile_secret_key": "dummy-global-turnstile-secret",
    }
    rendered_ssc = _render_k8s_secrets_multi_tenant("ssc", vault)
    rendered_masa = _render_k8s_secrets_multi_tenant("masa", vault)
    ssc = yaml.safe_load(rendered_ssc)["stringData"]
    masa = yaml.safe_load(rendered_masa)["stringData"]

    assert ssc["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-for-ssc"
    assert ssc["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-for-ssc"
    assert masa["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-for-masa"
    assert masa["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-for-masa"
    # No cross-tenant leakage and no pickup of the shared globals.
    assert "dummy-key-for-masa" not in rendered_ssc
    assert "dummy-secret-for-masa" not in rendered_ssc
    assert "dummy-key-for-ssc" not in rendered_masa
    assert "dummy-secret-for-ssc" not in rendered_masa
    assert "dummy-global-turnstile" not in rendered_ssc
    assert "dummy-global-turnstile" not in rendered_masa


def test_k8s_secrets_multi_tenant_has_no_shared_turnstile_fallback():
    # Only the unsuffixed global variables are defined: multi-tenant mode
    # must emit nothing rather than share one key across every club.
    vault = {
        "vault_turnstile_encryption_key": "dummy-global-turnstile-key",
        "vault_cloudflare_turnstile_secret_key": "dummy-global-turnstile-secret",
        "vault_django_secret_key": "dummy-global-django-key",
    }
    rendered = _render_k8s_secrets_multi_tenant("ssc", vault)
    data = yaml.safe_load(rendered)["stringData"]
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY" not in data
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY" not in data
    assert "dummy-global-turnstile" not in rendered


def test_k8s_secrets_multi_tenant_emits_each_turnstile_variable_independently():
    # The two Turnstile variables are guarded independently: a tenant
    # provisioned with only one of them (or with an empty value for one)
    # must still receive the other. Guards against a refactor merging the
    # two "{% if %}" blocks into a single both-must-be-set guard.
    vault = {
        "vault_django_secret_key": "dummy-global-django-key",
        # ssc has the encryption key but no Cloudflare secret.
        "vault_turnstile_encryption_key_ssc": "dummy-key-for-ssc",
        # masa has an EMPTY encryption key and no Cloudflare secret --
        # empty must be treated like unset (skipped, no empty entry).
        "vault_turnstile_encryption_key_masa": "",
        "vault_cloudflare_turnstile_secret_key_masa": "dummy-secret-for-masa",
    }
    ssc = yaml.safe_load(_render_k8s_secrets_multi_tenant("ssc", vault))["stringData"]
    masa = yaml.safe_load(_render_k8s_secrets_multi_tenant("masa", vault))["stringData"]

    assert ssc["TURNSTILE_SECRET_ENCRYPTION_KEY"] == "dummy-key-for-ssc"
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY" not in ssc
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY" not in masa
    assert masa["CLOUDFLARE_TURNSTILE_SECRET_KEY"] == "dummy-secret-for-masa"


def test_encryption_key_is_independent_of_the_cloudflare_secret():
    # The deployment encryption key and the club's Cloudflare secret are
    # separate vault variables: one must never stand in for the other.
    rendered = _render_env(
        vault_cloudflare_turnstile_secret_key="dummy-secret-only",
        vault_turnstile_encryption_key="dummy-key-only",
    )
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY=dummy-secret-only\n" in rendered
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY=dummy-key-only\n" in rendered

    keyless = _render_env(vault_cloudflare_turnstile_secret_key="dummy-secret-only")
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY=\n" in keyless
