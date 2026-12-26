"""Structural drift guards for single-host settings and deployment config.

The checked-in ``manage2soar/settings_single_host.py`` is the authoritative
module for developers and tests.  The m2s-app role still renders
``settings_single_host.py.j2`` over it on single-host hosts, so the template
must stay in sync; ``test_settings_single_host_template.py`` enforces that.

These are structural checks (presence, literals, and parsed bodies), not proof
of runtime equivalence.  Environment values, conditional branches, and helper
behavior still require deployment smoke testing.
"""

import ast
import re
import runpy
from pathlib import Path

import dotenv

from manage2soar.settings_env import is_test_settings_module, is_testing

ROLE_DIR = Path(__file__).parents[1]
REPO_ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "manage.py").exists()
)
BASE_SETTINGS = REPO_ROOT / "manage2soar" / "settings.py"
SINGLE_HOST_SETTINGS = REPO_ROOT / "manage2soar" / "settings_single_host.py"
ENV_TEMPLATE = ROLE_DIR / "templates" / "env.j2"
ROLE_DEFAULTS = ROLE_DIR / "defaults" / "main.yml"
ROLE_TASKS = ROLE_DIR / "tasks" / "main.yml"

SHARED_SECURITY_CONTRACT = {
    "AUTHENTICATION_BACKENDS",
    "CLOUDFLARE_TURNSTILE_SECRET_KEY",
    "CSRF_COOKIE_SAMESITE",
    "CSRF_TRUSTED_ORIGINS",
    "EMAIL_DEV_MODE",
    "EMAIL_TIMEOUT",
    "KIOSK_COOKIE_SECURE",
    "MIDDLEWARE",
    "SECURE_HSTS_SECONDS",
    "SESSION_COOKIE_SAMESITE",
    "SOCIAL_AUTH_PROTECTED_USER_FIELDS",
    "TINYMCE_JS_URL",
    "TURNSTILE_SECRET_ENCRYPTION_KEY",
    "TURNSTILE_VERIFY_TIMEOUT",
}

REQUIRED_DEPLOYMENT_ENV = {
    "ALLOWED_HOSTS",
    "CLUB_PREFIX",
    "DB_HOST",
    "DB_CONN_MAX_AGE",
    "DB_NAME",
    "DB_PASSWORD",
    "DB_PORT",
    "DB_USER",
    "DJANGO_DEBUG",
    "DJANGO_SECRET_KEY",
    "DJANGO_SETTINGS_MODULE",
    "IMPORT_EXPORT_TMP_DIR",
    "MEDIA_ROOT",
    "SITE_URL",
    "STATIC_ROOT",
}


def _tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def _assigned_names(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _module_literal(tree, name):
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} is not a module-level literal assignment")


def _context_processors(tree):
    """Template context processors a settings module registers.

    Reads the ``context_processors`` list inside ``TEMPLATES`` and any later
    ``TEMPLATES[0]["OPTIONS"]["context_processors"].append(...)`` calls.
    """
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "context_processors"
                    and isinstance(value, ast.List)
                ):
                    found.extend(ast.literal_eval(value))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Subscript)
            and isinstance(node.func.value.slice, ast.Constant)
            and node.func.value.slice.value == "context_processors"
        ):
            found.extend(ast.literal_eval(arg) for arg in node.args)
    return found


def test_base_and_single_host_register_the_same_context_processors():
    """Templates rely on these variables in both deployments (issue #1279)."""
    base = _context_processors(_tree(BASE_SETTINGS))
    single = _context_processors(_tree(SINGLE_HOST_SETTINGS))

    assert "notifications.context_processors.notifications" in base
    assert sorted(single) == sorted(base)


def test_ansible_role_deploys_the_single_host_settings_template():
    assert (ROLE_DIR / "templates" / "settings_single_host.py.j2").exists()
    tasks = ROLE_TASKS.read_text(encoding="utf-8")
    assert "src: settings_single_host.py.j2" in tasks
    assert 'dest: "{{ m2s_app_home }}/app/manage2soar/settings_single_host.py"' in tasks


def test_ansible_uses_the_checked_in_settings_module():
    defaults = ROLE_DEFAULTS.read_text(encoding="utf-8")
    assert re.search(
        r'^m2s_django_settings_module:\s*"manage2soar\.settings_single_host"$',
        defaults,
        re.MULTILINE,
    )


def test_single_host_settings_include_security_and_kiosk_contract():
    tree = _tree(SINGLE_HOST_SETTINGS)
    names = _assigned_names(tree)

    assert {"KIOSK_COOKIE_SECURE", "IMPORT_EXPORT_TMP_DIR"} <= names
    assert "members.auth_backends.QualificationPermissionBackend" in (
        _module_literal(tree, "AUTHENTICATION_BACKENDS")
    )
    assert "utils.middleware.KioskAutoLoginMiddleware" in _module_literal(
        tree, "MIDDLEWARE"
    )


def test_base_and_single_host_share_the_security_contract():
    base_tree = _tree(BASE_SETTINGS)
    single_tree = _tree(SINGLE_HOST_SETTINGS)

    assert SHARED_SECURITY_CONTRACT <= _assigned_names(base_tree)
    assert SHARED_SECURITY_CONTRACT <= _assigned_names(single_tree)
    assert "members.auth_backends.QualificationPermissionBackend" in (
        _module_literal(base_tree, "AUTHENTICATION_BACKENDS")
    )
    assert "utils.middleware.KioskAutoLoginMiddleware" in _module_literal(
        base_tree, "MIDDLEWARE"
    )
    assert _module_literal(base_tree, "SOCIAL_AUTH_PROTECTED_USER_FIELDS") == (
        _module_literal(single_tree, "SOCIAL_AUTH_PROTECTED_USER_FIELDS")
    )


def test_turnstile_timeout_parser_matches_single_host_settings(monkeypatch):
    """The duplicated timeout parser must behave identically in both modules.

    ``_parse_turnstile_verify_timeout`` is copy-pasted between
    settings.py and settings_single_host.py (settings modules cannot import
    each other), so behavior equivalence needs an executable guard, not just
    the assignment-presence check above.
    """
    from manage2soar.settings import _parse_turnstile_verify_timeout as base_parser

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *_args, **_kwargs: None)
    single_host = runpy.run_module("manage2soar.settings_single_host")
    single_host_parser = single_host["_parse_turnstile_verify_timeout"]

    cases = [
        ("7.5", 7.5),
        ("0.1", 0.5),  # clamped up to the minimum
        ("100", 30.0),  # clamped down to the maximum
        ("garbage", 5.0),
        ("nan", 5.0),
        ("-3", 5.0),
        ("", 5.0),
    ]
    for raw, expected in cases:
        monkeypatch.setenv("TURNSTILE_VERIFY_TIMEOUT", raw)
        assert base_parser() == expected, raw
        assert single_host_parser() == expected, raw


def test_single_host_debug_is_not_derived_from_test_detection():
    tree = _tree(SINGLE_HOST_SETTINGS)
    debug_assignment = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "DEBUG"
            for target in node.targets
        )
    )
    assert "TESTING" not in ast.unparse(debug_assignment.value)


def test_deployment_template_supplies_required_environment():
    env_template = ENV_TEMPLATE.read_text(encoding="utf-8")
    missing = {
        key
        for key in REQUIRED_DEPLOYMENT_ENV
        if not re.search(rf"^{re.escape(key)}=", env_template, re.MULTILINE)
    }
    assert not missing, f"env.j2 is missing: {', '.join(sorted(missing))}"


def test_db_sslmode_is_only_written_when_explicitly_configured():
    from jinja2 import Environment

    environment = Environment()
    environment.filters["bool"] = bool
    template = environment.from_string(ENV_TEMPLATE.read_text(encoding="utf-8"))
    common = {"m2s_extra_env_vars": {}}
    assert "DB_SSLMODE=" not in template.render(**common)
    assert "DB_SSLMODE=require" in template.render(**common, m2s_db_sslmode="require")


def test_single_host_settings_leave_sslmode_to_libpq_unless_overridden(monkeypatch):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.delenv("DB_SSLMODE", raising=False)
    monkeypatch.setenv("PGSSLMODE", "require")

    default_settings = runpy.run_module("manage2soar.settings_single_host")
    assert "OPTIONS" not in default_settings["DATABASES"]["default"]

    monkeypatch.setenv("DB_SSLMODE", "verify-full")
    overridden_settings = runpy.run_module("manage2soar.settings_single_host")
    assert overridden_settings["DATABASES"]["default"]["OPTIONS"] == {
        "sslmode": "verify-full"
    }


def test_base_settings_keep_require_ssl_fallback():
    source = BASE_SETTINGS.read_text(encoding="utf-8")
    assert '"sslmode": os.getenv("DB_SSLMODE", "require")' in source


def test_settings_module_detection_requires_a_name_token():
    assert is_test_settings_module("roles_permissions_postgres_test_settings")
    assert is_test_settings_module("manage2soar.settings_test")
    assert is_test_settings_module("manage2soar.test_settings")
    assert not is_test_settings_module("manage2soar.latest_settings")
    assert not is_test_settings_module("manage2soar.settings_single_host")


def test_test_detection_requires_a_runner_or_test_subcommand():
    module = "manage2soar.settings_single_host"
    assert not is_testing(
        settings_module=module, argv=["manage.py", "loaddata", "test"], modules={}
    )
    assert not is_testing(
        settings_module=module, argv=["manage.py", "loaddata", "latest"], modules={}
    )
    assert is_testing(settings_module=module, argv=["manage.py", "test"], modules={})
    assert is_testing(settings_module=module, argv=["/usr/bin/pytest"], modules={})
    assert is_testing(
        settings_module="manage2soar.settings_test",
        argv=["manage.py", "runserver"],
        modules={},
    )
