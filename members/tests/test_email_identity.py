import re
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse
from tablib import Dataset

from members.admin import CustomMemberChangeForm, CustomMemberCreationForm
from members.email_identity import email_matches
from members.forms import DirectRecipientPasswordResetForm
from members.models import Member
from members.resources import MemberResource
from members.tests.role_fixtures import seed_operational_grant_roles
from siteconfig.forms import VisitingPilotSignupForm


@pytest.mark.django_db
@pytest.mark.parametrize("first_superuser", [True, False])
def test_superuser_and_member_email_conflicts_both_directions(first_superuser):
    first = Member.objects.create_user(
        username="first", email=" Mixed@Example.com ", is_superuser=first_superuser
    )
    assert first.email == "mixed@example.com"
    with pytest.raises(ValidationError, match="already registered"):
        Member.objects.create_user(
            username="second",
            email="MIXED@example.com",
            is_superuser=not first_superuser,
        )
    other = Member.objects.create_user(
        username="editable", email="own@example.com", is_superuser=not first_superuser
    )
    other.email = "MIXED@example.com"
    with pytest.raises(ValidationError, match="already registered"):
        other.save(update_fields=["email"])
    with pytest.raises(ValidationError, match="already registered"):
        Member.objects.create_superuser(
            username="admin", email="mixed@example.com", password="secret"
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "email",
    [
        "mixed@example.com",
        " MIXED@EXAMPLE.COM ",
        "\tmixed@example.com\r\n",
        "\xa0mixed@example.com\u2003",
    ],
)
def test_database_rejects_conflicts_bypassing_model_validation(email):
    Member.objects.create_user(username="first", email="mixed@example.com")
    other = Member.objects.create_user(username="second", email="other@example.com")
    with pytest.raises(IntegrityError), transaction.atomic():
        Member.objects.filter(pk=other.pk).update(email=email)
    with pytest.raises(IntegrityError), transaction.atomic():
        Member.objects.bulk_create([Member(username="bulk", email=email)])


@pytest.mark.django_db
def test_database_allows_blank_emails_and_self_updates():
    members = Member.objects.bulk_create(
        [
            Member(username=f"blank{i}", email=email)
            for i, email in enumerate(["", "", " ", "\t\r\n", "\xa0\u2003"])
        ]
    )
    assert len(members) == 5
    member = Member.objects.create_user(username="normal", email="self@example.com")
    member.email = "SELF@example.com"
    member.full_clean(exclude=["membership_status"])
    member.save()
    assert member.email == "self@example.com"


@pytest.mark.django_db
def test_admin_forms_report_email_conflicts():
    Member.objects.create_user(username="existing", email="taken@example.com")
    form = CustomMemberCreationForm(
        data={
            "username": "new",
            "email": "TAKEN@example.com",
            "send_account_setup_email": True,
        }
    )
    assert not form.is_valid()
    assert "already registered" in str(form.errors["email"])
    member = Member.objects.create_user(username="edit", email="own@example.com")
    form = CustomMemberChangeForm(
        instance=member,
        data={"username": member.username, "email": "taken@example.com"},
    )
    assert not form.is_valid()
    assert "already registered" in str(form.errors["email"])


@pytest.mark.django_db
def test_import_rejects_conflicting_email_as_row_validation():
    Member.objects.create_user(username="existing", email="taken@example.com")
    dataset = Dataset(headers=["username", "email", "first_name", "last_name"])
    dataset.append(["newpilot", " TAKEN@example.com ", "New", "Pilot"])
    result = MemberResource().import_data(dataset, dry_run=True)
    assert result.has_validation_errors()
    assert "already registered" in str(result.invalid_rows[0].error)
    assert not Member.objects.filter(username="newpilot").exists()


@pytest.mark.django_db
def test_visiting_pilot_signup_checks_normalized_email():
    Member.objects.create_user(username="existing", email="taken@example.com")
    form = VisitingPilotSignupForm()
    form.cleaned_data = {"email": " TAKEN@example.com "}
    with pytest.raises(ValidationError, match="already registered"):
        form.clean_email()


@pytest.mark.django_db(transaction=True)
def test_preexisting_duplicates_audit_migration_and_recovery(
    client, mailoutbox, caplog
):
    """Exercise real duplicate rows in the pre-constraint schema, then restore it."""
    seed_operational_grant_roles()
    before = [("members", "0059_backfill_missing_role_assignment_events")]
    after = [("members", "0060_unique_member_emails")]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    created_ids = []
    try:
        executor.migrate(before)
        HistoricalMember = executor.loader.project_state(before).apps.get_model(
            "members", "Member"
        )
        for username, email, active, superuser in [
            ("legacy-admin", " Taken@example.com ", True, True),
            ("legacy-inactive", "\tTAKEN@EXAMPLE.COM\n", False, False),
            ("legacy-blank", "", False, False),
        ]:
            member = HistoricalMember.objects.create(
                username=username, email=email, is_active=active, is_superuser=superuser
            )
            created_ids.append(member.pk)
        original = list(
            HistoricalMember.objects.filter(pk__in=created_ids).values_list(
                "pk", "email"
            )
        )
        output = StringIO()
        with pytest.raises(CommandError, match="Duplicate emails found"):
            call_command("audit_member_emails", stdout=output)
        report = output.getvalue()
        assert "legacy-admin" in report and "superuser=True" in report
        assert "legacy-inactive" in report and "active=False" in report
        assert "legacy-blank" in report
        assert "taken@example.com" in report
        assert (
            list(
                HistoricalMember.objects.filter(pk__in=created_ids).values_list(
                    "pk", "email"
                )
            )
            == original
        )
        assert not list(
            DirectRecipientPasswordResetForm().get_users("taken@example.com")
        )
        # Exercise the configured URL as well as the form without disclosing ambiguity.
        response = client.post(
            reverse("password_reset"), {"email": "taken@example.com"}
        )
        assert response.status_code == 302
        assert not mailoutbox
        assert "ambiguous email identity" in caplog.text
        with pytest.raises(RuntimeError, match="legacy-inactive"):
            MigrationExecutor(connection).migrate(after)
        HistoricalMember.objects.filter(pk=created_ids[1]).update(
            email="resolved@example.com"
        )
        output = StringIO()
        call_command("audit_member_emails", stdout=output)
        assert "No conflicting nonblank emails found" in output.getvalue()
        MigrationExecutor(connection).migrate(after)
        assert email_matches(Member.objects.all(), "taken@example.com").count() == 1
    finally:
        try:
            if created_ids:
                HistoricalMember.objects.filter(pk__in=created_ids).delete()
        finally:
            MigrationExecutor(connection).migrate(latest)


@pytest.mark.django_db
def test_unicode_domain_uses_database_case_conversion_everywhere():
    original = "person@ΟΣ-test.example"
    member = Member.objects.create_user(
        username="unicode", email="placeholder@example.com"
    )
    # Preserve an address written before normalization was introduced.
    Member.objects.filter(pk=member.pk).update(email=original)
    assert email_matches(Member.objects.all(), original).get().pk == member.pk
    with pytest.raises(ValidationError, match="already registered"):
        Member.objects.create_user(username="duplicate-unicode", email=original)
    other = Member.objects.create_user(
        username="other-unicode", email="other@example.com"
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        Member.objects.filter(pk=other.pk).update(email=original)


@pytest.mark.django_db
def test_password_reset_trims_delivery_without_changing_token_identity(
    client, mailoutbox
):
    member = Member.objects.create_superuser(
        username="padded", email="padded@example.com", password="oldpassword"
    )
    historical = "\r\n Padded@example.com\t"
    Member.objects.filter(pk=member.pk).update(email=historical)
    response = client.post(reverse("password_reset"), {"email": "padded@example.com"})
    assert response.status_code == 302
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["Padded@example.com"]
    mailoutbox[0].message()  # Build the actual headers; must not raise BadHeaderError.
    match = re.search(r"/reset/[^/]+/([^/]+)/", mailoutbox[0].body)
    assert match is not None
    token = match.group(1)
    member.refresh_from_db()
    assert member.email == historical
    assert default_token_generator.check_token(member, token)


@pytest.mark.django_db
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("existing_conflict", [True, False])
def test_legacy_import_preflights_entire_source_before_any_writes(
    dry_run, existing_conflict
):
    if existing_conflict:
        Member.objects.create_user(username="existing", email="taken@example.com")
        rows = [("source-one", " TAKEN@example.com ")]
    else:
        rows = [
            ("source-one", "taken@example.com"),
            ("source-two", " TAKEN@example.com "),
        ]
    original_count = Member.objects.count()
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.description = [SimpleNamespace(name="handle"), SimpleNamespace(name="email")]
    cursor.fetchall.return_value = rows
    with patch(
        "members.management.commands.import_members_only.psycopg2.connect",
        return_value=conn,
    ):
        with pytest.raises(CommandError, match="source-one") as exc:
            call_command("import_members_only", dry_run=dry_run, stdout=StringIO())
    if not existing_conflict:
        assert "source-two" in str(exc.value)
    assert "no accounts were written" in str(exc.value)
    assert Member.objects.count() == original_count
