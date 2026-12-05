"""Tenant-local email identity rules shared by validation and database queries."""

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import Func, Value
from django.db.models.functions import Lower, NullIf

EMAIL_CONFLICT_MESSAGE = "This email address is already registered to another account."
# Frozen Unicode whitespace set: use identically in Python and PostgreSQL BTRIM.
EMAIL_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


class TrimEmail(Func):
    """Trim surrounding Unicode whitespace, including tabs and line endings.

    Keep this expression available for historical migrations.
    """

    function = "BTRIM"
    arity = 2

    def __init__(self, expression, **extra):
        super().__init__(expression, Value(EMAIL_WHITESPACE), **extra)

    def as_sqlite(self, compiler, connection, **extra_context):
        return super().as_sql(compiler, connection, function="TRIM", **extra_context)


def normalize_email(email):
    # Preserve spelling; database LOWER determines identity on both sides of queries.
    return (email or "").strip(EMAIL_WHITESPACE)


def canonical_email(email, *, using=DEFAULT_DB_ALIAS):
    """Canonicalize new writes with the same database functions as the index."""
    connection = connections[using]
    sql = "SELECT LOWER(BTRIM(%s, %s))"
    if connection.vendor == "sqlite":
        sql = "SELECT LOWER(TRIM(%s, %s))"
    with connection.cursor() as cursor:
        cursor.execute(sql, [email or "", EMAIL_WHITESPACE])
        return cursor.fetchone()[0]


def email_matches(queryset, email):
    """Use the same comparison as the unique database expression."""
    return queryset.alias(
        _identity_email=NullIf(Lower(TrimEmail("email")), Value(""))
    ).filter(_identity_email=Lower(TrimEmail(Value(email or ""))))


def validate_email_available(queryset, email, *, exclude_pk=None):
    if not normalize_email(email):
        return
    matches = email_matches(queryset, email)
    if exclude_pk is not None:
        matches = matches.exclude(pk=exclude_pk)
    if matches.exists():
        raise ValidationError({"email": EMAIL_CONFLICT_MESSAGE})


def email_audit(queryset):
    """Read every account; group using the database's identity comparison."""
    groups = {}
    blanks = []
    for row in (
        queryset.annotate(identity_email=Lower(TrimEmail("email")))
        .values(
            "pk", "username", "email", "is_active", "is_superuser", "identity_email"
        )
        .order_by("pk")
        .iterator()
    ):
        key = row.pop("identity_email")
        if not key:
            blanks.append(row)
        else:
            groups.setdefault(key, []).append(row)
    return {key: rows for key, rows in groups.items() if len(rows) > 1}, blanks
