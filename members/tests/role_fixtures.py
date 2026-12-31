"""Role prerequisites for tests that replay the operational grant migration."""

from django.contrib.auth.models import Group

from members.models import RoleMetadata


def seed_operational_grant_roles():
    """Restore the built-in rows that transactional test cleanup can flush."""
    for key, name in (
        ("webmasters", "Webmasters"),
        ("duty_officers", "Duty Officers"),
        ("towpilots", "Towpilots"),
    ):
        if RoleMetadata.objects.filter(key=key).exists():
            continue
        group, _ = Group.objects.get_or_create(name=name)
        RoleMetadata.objects.create(
            group=group, key=key, display_name=name, is_builtin=True
        )
