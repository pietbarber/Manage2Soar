"""Track settings environment keys without importing Django settings."""

import ast
import re
from importlib.util import resolve_name
from pathlib import Path

import pytest

REPO_ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "manage.py").is_file()
)


def _settings_sources(entrypoint):
    """Follow project-local imports, including shared settings and helpers."""
    pending = [entrypoint]
    visited = set()
    while pending:
        module = pending.pop()
        if module in visited or not module.startswith("manage2soar."):
            continue
        visited.add(module)
        path = REPO_ROOT.joinpath(*module.split(".")).with_suffix(".py")
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        yield path, tree
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported = resolve_name(
                    "." * node.level + (node.module or ""), module.rpartition(".")[0]
                )
                pending.append(imported)
                pending.extend(f"{imported}.{alias.name}" for alias in node.names)


def _environment_reads(tree):
    # Include equivalent accesses from "import os as ..." or "from os import ...".
    accessors = {"os.getenv", "os.environ.get"}
    mappings = {"os.environ"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os" and alias.asname:
                    accessors.update(
                        {f"{alias.asname}.getenv", f"{alias.asname}.environ.get"}
                    )
                    mappings.add(f"{alias.asname}.environ")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "getenv":
                    accessors.add(name)
                elif alias.name == "environ":
                    mappings.add(name)
                    accessors.add(f"{name}.get")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in accessors:
            if node.args:
                yield node.args[0]
            else:
                yield from (kw.value for kw in node.keywords if kw.arg == "key")
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and ast.unparse(node.value) in mappings
        ):
            yield node.slice


@pytest.mark.parametrize(
    "entrypoint", ["manage2soar.settings", "manage2soar.settings_single_host"]
)
def test_settings_environment_is_documented(entrypoint):
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    # Commented assignments document optional keys without opting in.
    documented = set(
        re.findall(r"^[ \t]*(?:#[ \t]*)?([A-Z][A-Z0-9_]*)=", example, re.MULTILINE)
    )

    missing = set()
    for path, tree in _settings_sources(entrypoint):
        for key in _environment_reads(tree):
            location = f"{path.relative_to(REPO_ROOT)}:{key.lineno}"
            assert isinstance(key, ast.Constant) and isinstance(key.value, str), (
                f"{location} reads a computed environment key. "
                "Extend the example contract to check its possible names."
            )
            if key.value not in documented:
                missing.add(f"{key.value} ({location})")

    assert not missing, "Add to .env.example:\n" + "\n".join(sorted(missing))


def test_gke_template_declares_required_environment():
    # Single-host has its own required-key check in test_settings_contract.py.
    # These GKE keys configure production startup, PostgreSQL, and GCS storage.
    relative_path = (
        "infrastructure/ansible/roles/gke-deploy/templates/k8s-secrets.yml.j2"
    )
    template = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
    declared = set(re.findall(r"^  ([A-Z][A-Z0-9_]*):", template, re.MULTILINE))
    required = {
        "DJANGO_SETTINGS_MODULE",
        "DJANGO_DEBUG",
        "DJANGO_SECRET_KEY",
        "DJANGO_ALLOWED_HOSTS",
        "SITE_URL",
        "CSRF_TRUSTED_ORIGINS",
        "DB_NAME",
        "DB_USER",
        "DB_PASSWORD",
        "DB_HOST",
        "DB_PORT",
        "DB_SSLMODE",
        "CLUB_PREFIX",
        "GS_BUCKET_NAME",
        "GS_IMPORT_EXPORT_BUCKET_NAME",
        "GS_NEWSLETTER_BUCKET_NAME",
    }
    missing = required - declared
    assert not missing, f"{relative_path} is missing: {', '.join(sorted(missing))}"
