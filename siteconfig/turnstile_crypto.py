"""Encrypted, write-only storage for the Contact Us Turnstile secret.

The plaintext secret is accepted only by the administrative credential flow and
is passed transiently to the verification helper.  This module never logs or
includes credential material in an exception.
"""

import logging

from cryptography.fernet import Fernet
from django.conf import settings

logger = logging.getLogger(__name__)


class TurnstileCredentialError(Exception):
    """A safe, non-sensitive credential configuration failure."""


def _get_fernet():
    key = getattr(settings, "TURNSTILE_SECRET_ENCRYPTION_KEY", "")
    if not key:
        raise TurnstileCredentialError(
            "The Turnstile encryption key is not configured."
        )
    try:
        if isinstance(key, str):
            key = key.encode("ascii")
        return Fernet(key)
    except (TypeError, ValueError, UnicodeError) as exc:
        # Do not chain the original exception: Fernet errors can contain the
        # supplied key material.  Log only the exception class name.
        logger.warning(
            "Turnstile encryption key rejected by Fernet (%s)", type(exc).__name__
        )
        raise TurnstileCredentialError(
            "The Turnstile encryption key is invalid."
        ) from None


def validate_turnstile_encryption_key():
    """Validate the dedicated key without returning or logging its value."""
    _get_fernet()


def encrypt_turnstile_secret(secret):
    """Return Fernet ciphertext for a non-empty plaintext secret."""
    if not isinstance(secret, str) or not secret:
        raise TurnstileCredentialError("A non-empty Turnstile secret is required.")
    try:
        return _get_fernet().encrypt(secret.encode("utf-8")).decode("ascii")
    except TurnstileCredentialError:
        raise
    except Exception as exc:
        # Class name only: the exception instance can carry key material.
        logger.warning(
            "Turnstile secret could not be encrypted (%s)", type(exc).__name__
        )
        raise TurnstileCredentialError(
            "The Turnstile secret could not be encrypted."
        ) from None


def decrypt_turnstile_secret(ciphertext):
    """Decrypt a stored credential, or return an empty string if absent."""
    if not ciphertext:
        return ""
    try:
        if isinstance(ciphertext, str):
            ciphertext = ciphertext.encode("ascii")
        plaintext = _get_fernet().decrypt(ciphertext).decode("utf-8")
    except TurnstileCredentialError:
        raise
    except Exception as exc:
        # InvalidToken, malformed ciphertext, and decoding errors all follow
        # the same fail-closed path.  Never expose the underlying exception;
        # log only the exception class name (the instance can carry key or
        # ciphertext material).
        logger.warning(
            "Stored Turnstile secret could not be decrypted (%s)", type(exc).__name__
        )
        raise TurnstileCredentialError(
            "The stored Turnstile secret could not be decrypted."
        ) from None
    if not plaintext:
        raise TurnstileCredentialError("The stored Turnstile secret is empty.")
    return plaintext


def _deferred_fields(site_config):
    """Return fields deferred on a Django model without triggering a load."""
    get_deferred_fields = getattr(site_config, "get_deferred_fields", None)
    if not callable(get_deferred_fields):
        return set()
    deferred = get_deferred_fields()
    # Django returns a set; anything else is treated as "no deferral data"
    # rather than raising on an unexpected object.
    if isinstance(deferred, (frozenset, set, list, tuple)):
        return set(deferred)
    return set()


def _ciphertext_from_storage(site_config):
    """Read ciphertext explicitly, without lazy-loading a deferred field.

    A deferred model attribute normally queries the database on access.  The
    verification path needs the value only when Turnstile is enabled, so use a
    scalar query instead of allowing an incidental attribute access to populate
    the model with credential material.  Whitespace-only values count as
    absent (stripped here) so this reader agrees with
    :func:`is_turnstile_secret_configured` on out-of-band data.
    """
    if "turnstile_secret_encrypted" not in _deferred_fields(site_config):
        return (getattr(site_config, "turnstile_secret_encrypted", "") or "").strip()
    if site_config.pk is None:
        return ""
    queryset = type(site_config).objects.using(site_config._state.db or "default")
    return (
        queryset.filter(pk=site_config.pk)
        .values_list("turnstile_secret_encrypted", flat=True)
        .first()
        or ""
    ).strip()


def is_turnstile_secret_configured(site_config):
    """Report credential presence with one scalar query at most.

    On a deferred instance the single column is fetched and stripped in
    Python rather than tested with SQL ``Trim``: SQLite and MySQL ``Trim``
    remove spaces only, so a tab- or newline-only value would count as
    "configured" there while the non-deferred path's ``strip()`` calls it
    absent.  Stripping in Python keeps both paths in exact agreement; the
    value (encrypted at rest) is held in a local and never lands on the
    model instance.
    """
    if "turnstile_secret_encrypted" not in _deferred_fields(site_config):
        return bool(
            (getattr(site_config, "turnstile_secret_encrypted", "") or "").strip()
        )
    if site_config.pk is None:
        return False

    queryset = type(site_config).objects.using(site_config._state.db or "default")
    value = (
        queryset.filter(pk=site_config.pk)
        .values_list("turnstile_secret_encrypted", flat=True)
        .first()
    )
    return bool(value and value.strip())


def get_turnstile_secret(site_config):
    """Return the plaintext credential only for an enabled configuration.

    The enablement check deliberately precedes access to the encrypted field:
    disabled mode performs no credential read or decryption.  On a deferred
    model instance, the enabled path uses an explicit scalar query instead of
    triggering Django's lazy-loading descriptor.
    """
    if not getattr(site_config, "turnstile_contact_enabled", False):
        return ""
    ciphertext = _ciphertext_from_storage(site_config)
    if not ciphertext:
        return ""
    return decrypt_turnstile_secret(ciphertext)
