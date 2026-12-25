"""Deployment configuration checks for encrypted Turnstile credential storage.

Issue #1099. The checks here run with every management command (unless
``--skip-checks`` is passed) so a malformed deployment key is surfaced at
deploy time instead of silently degrading every stored credential to a
runtime ``configuration-error``.  No check ever reads, prints, or includes
the key value.
"""

from django.conf import settings
from django.core.checks import Error, Warning, register

from .turnstile_crypto import (
    TurnstileCredentialError,
    validate_turnstile_encryption_key,
)

CHECK_ID = "siteconfig.E001"
CHECK_ID_LEGACY_IMPORT = "siteconfig.W001"


@register()
def check_turnstile_encryption_key(app_configs, **kwargs):
    """Flag a set-but-invalid ``TURNSTILE_SECRET_ENCRYPTION_KEY``.

    An unset key is a valid state: Turnstile may simply not be in use, and
    the credential flow fails closed with a safe message in that case.  A
    key that is present but not a usable Fernet key would make every stored
    credential undecryptable, so it is reported as a deployment error.  The
    message never contains the key.

    A key that is lost, rotated, or missing from an environment that needs
    it cannot be fully caught here -- this check only sees the *configured*
    value.  The one detectable combination is reported as a warning: the
    legacy plaintext ``CLOUDFLARE_TURNSTILE_SECRET_KEY`` is set while
    ``TURNSTILE_SECRET_ENCRYPTION_KEY`` is not, meaning migration 0065 has
    something to encrypt but no key to encrypt it with.  Any other missing-
    key deployment surfaces at runtime as ``configuration-error`` logs and
    webmaster alerts until the key is restored (docs/turnstile-contact-
    protection.md, Backup and restore).
    """
    key = getattr(settings, "TURNSTILE_SECRET_ENCRYPTION_KEY", "")
    if not key:
        legacy_secret = getattr(settings, "CLOUDFLARE_TURNSTILE_SECRET_KEY", "")
        if legacy_secret:
            return [
                Warning(
                    "CLOUDFLARE_TURNSTILE_SECRET_KEY is set but "
                    "TURNSTILE_SECRET_ENCRYPTION_KEY is not, so the legacy "
                    "Turnstile credential has no encryption key: migration "
                    "0065 cannot encrypt it and the credential flow will "
                    "fail closed. Set TURNSTILE_SECRET_ENCRYPTION_KEY "
                    "before running migrations (or enter the secret in the "
                    "SiteConfiguration admin and remove the legacy "
                    "variable). See docs/turnstile-contact-protection.md.",
                    id=CHECK_ID_LEGACY_IMPORT,
                )
            ]
        return []
    try:
        validate_turnstile_encryption_key()
    except TurnstileCredentialError:
        return [
            Error(
                "The TURNSTILE_SECRET_ENCRYPTION_KEY setting is not a valid "
                "Fernet key, so stored Turnstile credentials cannot be read. "
                "Restore or regenerate the deployment key and follow the "
                "rotation guidance in docs/turnstile-contact-protection.md.",
                id=CHECK_ID,
            )
        ]
    return []
