"""Render/parse tests for the newsletter cutover env plumbing (issue #1235).

``NEWSLETTER_CUTOVER_REDIRECTS`` carries a JSON object, and the verbatim
``gke_extra_env`` / ``m2s_extra_env_vars`` pass-throughs render values
unescaped into double-quoted YAML (and dotenv) scalars, where embedded JSON
double quotes corrupt the document. The cutover therefore has its own
tenant-scoped inventory variables, serialized with ``tojson`` into a quoted
scalar:

- GKE multi-tenant: ``newsletter_cutover_redirects`` on the tenant entry of
  ``gke_tenants`` (rendered by k8s-secrets.yml.j2)
- GKE single-tenant: ``gke_newsletter_cutover_redirects``
- single-host: ``m2s_newsletter_cutover_redirects`` (rendered by env.j2)

These tests render the templates with plain jinja2 (stubbing only what
ansible provides) and prove, via yaml/json parsing, that configuring one
tenant round-trips the exact mapping while other tenants stay unset.
"""

import json
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment

to_bool = pytest.importorskip("ansible.plugins.filter.core").to_bool

ROLE = Path(__file__).parents[1]
GKE_ROLE = ROLE.parent / "gke-deploy"

# A mapping with characters the escaping must survive: query separators
# (tojson escapes & as <&>) and a JSON-hostile value shape.
MAPPING = {
    "legacy-newsletter-page": "/newsletters/",
    "archive/old-issue": "/newsletters/?year=2024&month=5",
}


def _render_k8s_secrets(**extra):
    env = Environment()
    env.filters["bool"] = to_bool
    env.globals["lookup"] = lambda *args, **kwargs: "1970-01-01T00:00:00Z"
    template = env.from_string((GKE_ROLE / "templates/k8s-secrets.yml.j2").read_text())
    return template.render(
        ansible_date_time={"iso8601": "2026-01-01T00:00:00Z"},
        gke_club_prefix="testclub",
        mail_domain="club.example.org",
        **extra,
    )


def _render_k8s_secrets_multi_tenant(club_prefix, tenants):
    # Render ONE tenant of a SHARED multi-tenant inventory: every render
    # sees all tenants, so only the per-tenant wiring can separate them.
    env = Environment()
    env.filters["bool"] = to_bool
    env.globals["lookup"] = lambda *args, **kwargs: "1970-01-01T00:00:00Z"
    template = env.from_string((GKE_ROLE / "templates/k8s-secrets.yml.j2").read_text())
    return template.render(
        ansible_date_time={"iso8601": "2026-01-01T00:00:00Z"},
        gke_multi_tenant=True,
        gke_tenants=tenants,
        gke_club_prefix=club_prefix,
        mail_domain="club.example.org",
    )


def _render_env(**extra):
    env = Environment()
    env.filters["bool"] = to_bool
    template = env.from_string((ROLE / "templates/env.j2").read_text())
    return template.render(
        m2s_google_oauth_enabled=False,
        m2s_extra_env_vars={},
        **extra,
    )


def _cutover_entry(secret_data):
    """Return the parsed NEWSLETTER_CUTOVER_REDIRECTS value from a
    rendered k8s Secret stringData mapping."""
    return json.loads(secret_data["NEWSLETTER_CUTOVER_REDIRECTS"])


def test_k8s_secrets_single_tenant_round_trips_the_mapping():
    rendered = _render_k8s_secrets(gke_newsletter_cutover_redirects=MAPPING)
    data = yaml.safe_load(rendered)["stringData"]

    # The document parses as YAML and the value json.loads()es back to the
    # exact inventory mapping -- the tojson/single-quoted-scalar path, not
    # the verbatim gke_extra_env pass-through, produced it.
    assert _cutover_entry(data) == MAPPING


def test_k8s_secrets_single_tenant_omits_key_when_unset():
    without = yaml.safe_load(_render_k8s_secrets())["stringData"]
    empty = yaml.safe_load(_render_k8s_secrets(gke_newsletter_cutover_redirects={}))[
        "stringData"
    ]

    # Unset and empty both emit nothing: the app boots with no redirects
    # and legacy pages keep serving (fail-safe), rather than receiving an
    # empty mapping that looks configured.
    assert "NEWSLETTER_CUTOVER_REDIRECTS" not in without
    assert "NEWSLETTER_CUTOVER_REDIRECTS" not in empty


def test_k8s_secrets_multi_tenant_only_configured_tenant_gets_the_mapping():
    tenants = [
        {"prefix": "ssc", "name": "SSC", "newsletter_cutover_redirects": MAPPING},
        {"prefix": "masa", "name": "MASA"},
    ]
    ssc = yaml.safe_load(_render_k8s_secrets_multi_tenant("ssc", tenants))["stringData"]
    masa = yaml.safe_load(_render_k8s_secrets_multi_tenant("masa", tenants))[
        "stringData"
    ]

    # The configured tenant round-trips the exact mapping...
    assert _cutover_entry(ssc) == MAPPING
    # ...while the other tenant stays unset and never sees the mapping.
    assert "NEWSLETTER_CUTOVER_REDIRECTS" not in masa
    assert "legacy-newsletter-page" not in _render_k8s_secrets_multi_tenant(
        "masa", tenants
    )


def test_k8s_secrets_multi_tenant_treats_empty_mapping_as_unset():
    tenants = [
        {"prefix": "ssc", "name": "SSC", "newsletter_cutover_redirects": {}},
        {"prefix": "masa", "name": "MASA"},
    ]
    for prefix in ("ssc", "masa"):
        data = yaml.safe_load(_render_k8s_secrets_multi_tenant(prefix, tenants))[
            "stringData"
        ]
        assert "NEWSLETTER_CUTOVER_REDIRECTS" not in data


def test_env_template_round_trips_the_mapping():
    rendered = _render_env(m2s_newsletter_cutover_redirects=MAPPING)
    entries = dict(
        line.split("=", 1)
        for line in rendered.splitlines()
        if line.startswith("NEWSLETTER_CUTOVER_REDIRECTS=")
    )

    # The dotenv value is the JSON object itself; json.loads()ing it gives
    # back the exact inventory mapping.
    assert json.loads(entries["NEWSLETTER_CUTOVER_REDIRECTS"]) == MAPPING


def test_env_template_omits_entry_when_unset():
    without = _render_env()
    empty = _render_env(m2s_newsletter_cutover_redirects={})

    assert "NEWSLETTER_CUTOVER_REDIRECTS=" not in without
    assert "NEWSLETTER_CUTOVER_REDIRECTS=" not in empty
