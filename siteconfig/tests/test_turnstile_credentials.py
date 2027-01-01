"""Tests for encrypted, write-only Contact Us Turnstile credentials."""

import importlib
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core import serializers
from django.test import override_settings

from siteconfig.admin import SiteConfigurationAdminForm
from siteconfig.models import SiteConfiguration
from siteconfig.turnstile_crypto import (
    TurnstileCredentialError,
    decrypt_turnstile_secret,
    encrypt_turnstile_secret,
    get_turnstile_secret,
)

TEST_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
OTHER_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")
TEST_SECRET = "turnstile-private-secret"


def _crypto_settings(key=TEST_ENCRYPTION_KEY):
    return override_settings(TURNSTILE_SECRET_ENCRYPTION_KEY=key)


def _config(**kwargs):
    values = {
        "club_name": "Credential Test Club",
        "domain_name": "credential-test.example",
        "club_abbreviation": "CTC",
    }
    values.update(kwargs)
    return SiteConfiguration.objects.create(**values)


def _admin_data(config, **updates):
    """Build valid admin data from the form's current initial values."""
    data = dict(SiteConfigurationAdminForm(instance=config).initial)
    data.update(updates)
    return data


@_crypto_settings()
def test_turnstile_crypto_round_trip_stores_ciphertext_not_plaintext():
    ciphertext = encrypt_turnstile_secret(TEST_SECRET)

    assert ciphertext != TEST_SECRET
    assert TEST_SECRET not in ciphertext
    assert decrypt_turnstile_secret(ciphertext) == TEST_SECRET


@pytest.mark.parametrize("key", ["", "not-a-valid-fernet-key"])
def test_turnstile_crypto_key_errors_are_safe_and_do_not_chain(key):
    with _crypto_settings(key):
        with pytest.raises(TurnstileCredentialError) as exc_info:
            encrypt_turnstile_secret(TEST_SECRET)

    message = str(exc_info.value)
    assert "encryption key" in message
    assert TEST_SECRET not in message
    if key:
        assert key not in message
    assert exc_info.value.__cause__ is None


@_crypto_settings()
def test_turnstile_crypto_rejects_malformed_ciphertext_without_leaking():
    with pytest.raises(TurnstileCredentialError) as exc_info:
        decrypt_turnstile_secret("not-valid-ciphertext")

    assert "could not be decrypted" in str(exc_info.value)
    assert "not-valid-ciphertext" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@_crypto_settings()
def test_turnstile_crypto_rejects_ciphertext_from_another_key():
    ciphertext = encrypt_turnstile_secret(TEST_SECRET)

    with _crypto_settings(OTHER_ENCRYPTION_KEY):
        with pytest.raises(TurnstileCredentialError) as exc_info:
            decrypt_turnstile_secret(ciphertext)

    assert "could not be decrypted" in str(exc_info.value)
    assert ciphertext not in str(exc_info.value)
    assert TEST_SECRET not in str(exc_info.value)


def test_get_turnstile_secret_disabled_mode_does_not_read_credential():
    class DisabledConfig:
        turnstile_contact_enabled = False

        @property
        def turnstile_secret_encrypted(self):
            raise AssertionError("disabled mode must not read the encrypted field")

    assert get_turnstile_secret(DisabledConfig()) == ""


@_crypto_settings()
def test_get_turnstile_secret_enabled_mode_decrypts_only_present_credential():
    ciphertext = encrypt_turnstile_secret(TEST_SECRET)
    enabled = SimpleNamespace(
        turnstile_contact_enabled=True,
        turnstile_secret_encrypted=ciphertext,
    )
    missing = SimpleNamespace(
        turnstile_contact_enabled=True,
        turnstile_secret_encrypted="",
    )

    assert get_turnstile_secret(enabled) == TEST_SECRET
    assert get_turnstile_secret(missing) == ""


@pytest.mark.django_db
@_crypto_settings()
def test_admin_form_does_not_expose_or_initialize_stored_credential():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    form = SiteConfigurationAdminForm(instance=config)

    assert "turnstile_secret_encrypted" not in form.fields
    assert form.fields["turnstile_secret"].widget.render_value is False
    assert form.fields["turnstile_secret"].initial == ""
    assert form.initial["turnstile_secret"] == ""
    assert form.initial["turnstile_secret_clear"] is False
    rendered = form.as_p()
    assert TEST_SECRET not in rendered
    assert config.turnstile_secret_encrypted not in rendered


@pytest.mark.django_db
@_crypto_settings()
def test_admin_form_blank_secret_preserves_existing_ciphertext():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    original = config.turnstile_secret_encrypted
    form = SiteConfigurationAdminForm(
        data=_admin_data(config, turnstile_secret="", turnstile_secret_clear=False),
        instance=config,
    )

    assert form.is_valid(), form.errors
    form.save()
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == original


@pytest.mark.django_db
@_crypto_settings()
def test_admin_form_replaces_and_rotates_secret_without_retaining_plaintext():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    original = config.turnstile_secret_encrypted
    replacement = "replacement-private-secret"
    form = SiteConfigurationAdminForm(
        data=_admin_data(config, turnstile_secret=replacement),
        instance=config,
    )

    assert form.is_valid(), form.errors
    assert replacement not in form.cleaned_data.values()
    form.save()
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted != original
    assert decrypt_turnstile_secret(config.turnstile_secret_encrypted) == replacement
    assert replacement not in str(form.errors)


@pytest.mark.django_db
@_crypto_settings()
def test_admin_form_explicitly_clears_secret():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    form = SiteConfigurationAdminForm(
        data=_admin_data(config, turnstile_secret_clear=True), instance=config
    )

    assert form.is_valid(), form.errors
    form.save()
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == ""


@pytest.mark.django_db
@_crypto_settings()
def test_admin_form_rejects_replace_and_clear_without_exposing_values():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    original = config.turnstile_secret_encrypted
    replacement = "ambiguous-private-secret"
    form = SiteConfigurationAdminForm(
        data=_admin_data(
            config,
            turnstile_secret=replacement,
            turnstile_secret_clear=True,
        ),
        instance=config,
    )

    assert not form.is_valid()
    assert "turnstile_secret" in form.errors
    assert replacement not in str(form.errors)
    assert replacement not in form.as_p()
    assert original not in form.as_p()
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == original


@pytest.mark.django_db
def test_admin_form_encryption_failure_is_safe_and_preserves_existing_secret():
    config = _config(turnstile_secret_encrypted="existing-ciphertext")
    replacement = "private-secret-that-must-not-leak"
    with _crypto_settings(""):
        form = SiteConfigurationAdminForm(
            data=_admin_data(config, turnstile_secret=replacement), instance=config
        )
        assert not form.is_valid()

    assert "encryption-key" in str(form.errors)
    assert replacement not in str(form.errors)
    assert replacement not in form.as_p()
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == "existing-ciphertext"


@pytest.mark.django_db
@_crypto_settings()
def test_fixture_serialization_omits_encrypted_credential_field():
    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))

    serialized = serializers.serialize("json", [config])

    assert "turnstile_secret_encrypted" not in serialized
    assert TEST_SECRET not in serialized
    assert config.turnstile_secret_encrypted not in serialized


@pytest.mark.django_db
@_crypto_settings()
def test_admin_change_message_uses_labels_not_credential_values():
    from django import forms
    from django.contrib.admin.options import ModelAdmin
    from django.contrib.admin.sites import AdminSite
    from django.test import RequestFactory

    config = _config(turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET))
    replacement = "audit-private-secret"
    form = SiteConfigurationAdminForm(
        data=_admin_data(config, turnstile_secret=replacement), instance=config
    )
    assert form.is_valid(), form.errors
    request = RequestFactory().post("/admin/")
    request.user = SimpleNamespace()
    model_admin = ModelAdmin(SiteConfiguration, AdminSite())

    # cast: django-stubs does not declare ModelForm as a Form subclass,
    # although at runtime it is one and ModelAdmin expects a Form.
    message = str(
        model_admin.construct_change_message(request, cast(forms.Form, form), [])
    )

    assert "Turnstile secret key" in message
    assert replacement not in message
    assert config.turnstile_secret_encrypted not in message


def _migration_schema_editor():
    return SimpleNamespace(connection=SimpleNamespace(alias="default"))


def _migration_module():
    return importlib.import_module(
        "siteconfig.migrations.0065_siteconfiguration_turnstile_secret_encrypted"
    )


@pytest.mark.django_db
def test_legacy_secret_migration_encrypts_without_storing_plaintext(capfd):
    from django.apps import apps as django_apps

    config = _config()
    with override_settings(
        CLOUDFLARE_TURNSTILE_SECRET_KEY=TEST_SECRET,
        TURNSTILE_SECRET_ENCRYPTION_KEY=TEST_ENCRYPTION_KEY,
    ):
        _migration_module().migrate_legacy_secret(
            django_apps, _migration_schema_editor()
        )

    config.refresh_from_db()
    assert config.turnstile_secret_encrypted != TEST_SECRET
    with _crypto_settings():
        assert (
            decrypt_turnstile_secret(config.turnstile_secret_encrypted) == TEST_SECRET
        )
    output = capfd.readouterr()
    assert TEST_SECRET not in output.out
    assert TEST_SECRET not in output.err


@pytest.mark.django_db
@pytest.mark.parametrize(
    "legacy_secret,encryption_key",
    [
        ("", TEST_ENCRYPTION_KEY),
        (TEST_SECRET, ""),
        (TEST_SECRET, "not-a-valid-fernet-key"),
    ],
    ids=["missing-secret", "missing-key", "invalid-key"],
)
def test_legacy_secret_migration_leaves_credential_untouched_when_unavailable(
    legacy_secret, encryption_key
):
    from django.apps import apps as django_apps

    config = _config(turnstile_secret_encrypted="existing-ciphertext")
    with override_settings(
        CLOUDFLARE_TURNSTILE_SECRET_KEY=legacy_secret,
        TURNSTILE_SECRET_ENCRYPTION_KEY=encryption_key,
    ):
        _migration_module().migrate_legacy_secret(
            django_apps, _migration_schema_editor()
        )

    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == "existing-ciphertext"


@pytest.mark.django_db
@_crypto_settings()
def test_deferred_credential_access_uses_scalar_queries(django_assert_num_queries):
    config = _config(
        turnstile_contact_enabled=True,
        turnstile_secret_encrypted=encrypt_turnstile_secret(TEST_SECRET),
    )
    deferred = SiteConfiguration.objects.defer("turnstile_secret_encrypted").get(
        pk=config.pk
    )

    assert "turnstile_secret_encrypted" in deferred.get_deferred_fields()
    with django_assert_num_queries(1):
        assert deferred.turnstile_secret_configured is True
    assert "turnstile_secret_encrypted" not in deferred.__dict__

    with django_assert_num_queries(1):
        assert get_turnstile_secret(deferred) == TEST_SECRET
    assert "turnstile_secret_encrypted" not in deferred.__dict__


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["   ", "\t", " \t\n "])
def test_whitespace_only_ciphertext_counts_as_absent_on_deferred_path(
    blank, django_assert_num_queries
):
    # Both presence-check paths strip in Python, so whitespace-only
    # ciphertext stored in the database never counts as "configured" -- and
    # tabs/newlines matter here because SQL Trim (the old deferred-path
    # mechanism) removes spaces only on SQLite and MySQL.
    config = _config(turnstile_secret_encrypted=blank)
    deferred = SiteConfiguration.objects.defer("turnstile_secret_encrypted").get(
        pk=config.pk
    )

    assert config.turnstile_secret_configured is False
    with django_assert_num_queries(1):
        assert deferred.turnstile_secret_configured is False
    assert "turnstile_secret_encrypted" not in deferred.__dict__


@_crypto_settings()
def test_get_turnstile_secret_treats_whitespace_ciphertext_as_absent():
    # A whitespace-only value strips to "" before decryption is even
    # attempted, so no (guaranteed-to-fail) decrypt call happens and no
    # "could not be decrypted" alert noise is produced.
    with patch(
        "siteconfig.turnstile_crypto.decrypt_turnstile_secret",
        side_effect=AssertionError("decryption must not run for absent ciphertext"),
    ):
        assert (
            get_turnstile_secret(
                SimpleNamespace(
                    turnstile_contact_enabled=True, turnstile_secret_encrypted="  \t "
                )
            )
            == ""
        )


@pytest.mark.django_db
def test_saving_deferred_configuration_does_not_load_credential():
    ciphertext = "stored-ciphertext"
    config = _config(turnstile_secret_encrypted=ciphertext)
    deferred = SiteConfiguration.objects.defer("turnstile_secret_encrypted").get(
        pk=config.pk
    )
    deferred.club_name = "Updated Credential Test Club"

    deferred.save()

    assert "turnstile_secret_encrypted" not in deferred.__dict__
    config.refresh_from_db()
    assert config.turnstile_secret_encrypted == ciphertext
    assert config.club_name == "Updated Credential Test Club"


@pytest.mark.django_db
def test_full_clean_on_deferred_configuration_does_not_load_credential():
    config = _config(turnstile_secret_encrypted="stored-ciphertext")
    deferred = SiteConfiguration.objects.defer("turnstile_secret_encrypted").get(
        pk=config.pk
    )

    deferred.full_clean()

    assert "turnstile_secret_encrypted" not in deferred.__dict__


@pytest.mark.django_db
def test_saving_deferred_sensitive_fields_does_not_load_them():
    webcam_url = "https://user:password@example.invalid/snapshot"
    config = _config(
        turnstile_secret_encrypted="stored-ciphertext",
        webcam_snapshot_url=webcam_url,
    )
    deferred = SiteConfiguration.objects.defer(
        "webcam_snapshot_url", "turnstile_secret_encrypted"
    ).get(pk=config.pk)
    deferred.club_name = "Updated Sensitive Configuration Club"

    deferred.save()

    assert "webcam_snapshot_url" not in deferred.__dict__
    assert "turnstile_secret_encrypted" not in deferred.__dict__
    config.refresh_from_db()
    assert config.webcam_snapshot_url == webcam_url
    assert config.turnstile_secret_encrypted == "stored-ciphertext"
    assert config.club_name == "Updated Sensitive Configuration Club"


@pytest.mark.django_db
def test_full_clean_on_deferred_sensitive_fields_does_not_load_them():
    config = _config(
        turnstile_secret_encrypted="stored-ciphertext",
        webcam_snapshot_url="https://user:password@example.invalid/snapshot",
    )
    deferred = SiteConfiguration.objects.defer(
        "webcam_snapshot_url", "turnstile_secret_encrypted"
    ).get(pk=config.pk)

    deferred.full_clean()

    assert "webcam_snapshot_url" not in deferred.__dict__
    assert "turnstile_secret_encrypted" not in deferred.__dict__


@pytest.mark.django_db
def test_disabled_deferred_configuration_does_not_query_credential(
    django_assert_num_queries,
):
    config = _config(
        turnstile_contact_enabled=False,
        turnstile_secret_encrypted="stored-ciphertext",
    )
    deferred = SiteConfiguration.objects.defer("turnstile_secret_encrypted").get(
        pk=config.pk
    )

    with django_assert_num_queries(0):
        assert get_turnstile_secret(deferred) == ""
    assert "turnstile_secret_encrypted" not in deferred.__dict__


@pytest.mark.django_db
def test_legacy_migration_database_error_does_not_expose_parameters(caplog):
    from django.apps import apps as django_apps

    _config()
    with override_settings(
        CLOUDFLARE_TURNSTILE_SECRET_KEY=TEST_SECRET,
        TURNSTILE_SECRET_ENCRYPTION_KEY=TEST_ENCRYPTION_KEY,
    ):
        with patch(
            "django.db.models.query.QuerySet.update",
            side_effect=RuntimeError(f"database failed with {TEST_SECRET}"),
        ):
            with pytest.raises(RuntimeError) as exc_info:
                _migration_module().migrate_legacy_secret(
                    django_apps, _migration_schema_editor()
                )

    message = str(exc_info.value)
    assert "could not be migrated" in message
    assert TEST_SECRET not in message
    assert exc_info.value.__cause__ is None
    # The failure is diagnosable: the exception class name is logged so the
    # operator knows what went wrong, but neither the exception message
    # (which carries the secret here) nor the raised chain does.
    assert "RuntimeError" in caplog.text
    assert TEST_SECRET not in caplog.text


def test_system_check_accepts_a_valid_encryption_key():
    from siteconfig.checks import check_turnstile_encryption_key

    with _crypto_settings():
        assert check_turnstile_encryption_key(None) == []


def test_system_check_passes_when_the_key_is_unset():
    # An unset key is a legitimate state (Turnstile simply not in use) as
    # long as no legacy secret is waiting to be encrypted; the credential
    # flow fails closed at runtime with a safe message.
    from siteconfig.checks import check_turnstile_encryption_key

    with (
        _crypto_settings(key=""),
        override_settings(CLOUDFLARE_TURNSTILE_SECRET_KEY=""),
    ):
        assert check_turnstile_encryption_key(None) == []


def test_system_check_warns_when_legacy_secret_has_no_encryption_key():
    # The one detectable missing-key deployment: the legacy plaintext secret
    # is set but the encryption key is not, so migration 0065 has nothing to
    # encrypt it with. Warn (not Error: a fresh deployment without Turnstile
    # may still carry the legacy var), and never include either value.
    from django.core.checks import Warning

    from siteconfig.checks import (
        CHECK_ID_LEGACY_IMPORT,
        check_turnstile_encryption_key,
    )

    with (
        _crypto_settings(key=""),
        override_settings(CLOUDFLARE_TURNSTILE_SECRET_KEY=TEST_SECRET),
    ):
        results = check_turnstile_encryption_key(None)

    assert len(results) == 1
    assert isinstance(results[0], Warning)
    assert results[0].id == CHECK_ID_LEGACY_IMPORT
    assert "CLOUDFLARE_TURNSTILE_SECRET_KEY" in results[0].msg
    assert "TURNSTILE_SECRET_ENCRYPTION_KEY" in results[0].msg
    assert TEST_SECRET not in results[0].msg


def test_system_check_flags_a_malformed_key_without_exposing_it():
    from siteconfig.checks import CHECK_ID, check_turnstile_encryption_key

    with _crypto_settings(key="not-a-valid-fernet-key"):
        errors = check_turnstile_encryption_key(None)

    assert len(errors) == 1
    assert errors[0].id == CHECK_ID
    assert "not-a-valid-fernet-key" not in errors[0].msg


@pytest.mark.django_db
def test_system_check_command_reports_malformed_key_as_deployment_error():
    # Registration guard: the check must be wired up through
    # siteconfig.apps ready() so a malformed key fails `manage.py check`
    # (and therefore every management command), not just the function.
    from django.core.management import call_command
    from django.core.management.base import SystemCheckError

    from siteconfig.checks import CHECK_ID

    with _crypto_settings(key="not-a-valid-fernet-key"):
        with pytest.raises(SystemCheckError) as exc_info:
            call_command("check")

    assert CHECK_ID in str(exc_info.value)


@pytest.mark.django_db
def test_system_check_command_passes_with_a_valid_key():
    from django.core.management import call_command

    with _crypto_settings():
        # Raises SystemCheckError only if some check reports an error.
        call_command("check")
