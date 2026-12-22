"""Reusable Cloudflare Turnstile server-side verification (issue #1099).

Framework-light helpers shared by the Contact Us form today and by future
signup/application forms later. The module deliberately knows nothing about
Django models or request objects: callers pass plain values and receive a
:class:`TurnstileResult`.

Security rules baked in here:

* The secret is only ever read from ``settings.CLOUDFLARE_TURNSTILE_SECRET_KEY``
  by the caller and passed in as a keyword argument -- it is never stored on,
  or read from, ``SiteConfiguration``.
* Verification never logs the token, the secret, response bodies, or Cloudflare
  message contents -- only outcome categories, error codes, HTTP status codes,
  and rejected hostnames (none of which are secrets).
* The response contract is strict: ``success`` must be the boolean ``True``
  and a success response must carry a usable hostname. Malformed or junk
  responses are rejections, never accepted.
* Requests use a bounded timeout; verification never blocks a request
  indefinitely.

Outcome categories returned in :attr:`TurnstileResult.outcome` (canonical
vocabulary: :data:`TURNSTILE_OUTCOMES`):

* ``success`` -- token verified against a permitted hostname.
* ``invalid-token`` -- ``missing-input-response`` / ``invalid-input-response``,
  and the fail-closed default for any unknown or absent error codes.
* ``expired-or-duplicate`` -- ``timeout-or-duplicate``; callers show a
  "verification expired, please re-verify" message rather than a generic
  failure.
* ``configuration-error`` -- ``missing-input-secret`` /
  ``invalid-input-secret`` (credential problems only), or an enabled tenant
  whose site key/secret is not configured. These are the only category that
  warrants an operational webmaster alert.
* ``service-error`` -- ``bad-request`` / ``internal-error`` per Cloudflare's
  docs, plus network exceptions, non-200 responses and malformed JSON.
* ``timeout`` -- our bounded request timeout fired.
* ``invalid-response`` -- ``success: true`` with a missing, blank, or
  malformed hostname.
* ``disabled`` -- the tenant has Turnstile switched off; no network call was
  made.
* ``hostname-mismatch`` -- the token verified, but Cloudflare's hostname is
  not one this tenant serves the form from.
"""

import logging
import re
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

# Default bounded timeout for the siteverify POST; callers may override with
# settings.TURNSTILE_VERIFY_TIMEOUT (validated at settings load).
DEFAULT_VERIFY_TIMEOUT = 5.0

# Cloudflare-documented siteverify error codes, grouped by outcome.
_INVALID_TOKEN_CODES = frozenset({"missing-input-response", "invalid-input-response"})
_CONFIGURATION_ERROR_CODES = frozenset({"missing-input-secret", "invalid-input-secret"})
_SERVICE_ERROR_CODES = frozenset({"bad-request", "internal-error"})

# Canonical vocabulary for ``TurnstileResult.outcome``. Consumers (e.g.
# cms/views.py) map visitor-facing messages per outcome; keep this set in
# sync with the module docstring when adding a category.
TURNSTILE_OUTCOMES = frozenset(
    {
        "success",
        "invalid-token",
        "expired-or-duplicate",
        "configuration-error",
        "service-error",
        "timeout",
        "invalid-response",
        "disabled",
        "hostname-mismatch",
    }
)

# Stable ``detail`` markers for enabled-but-unconfigured tenants. These are a
# cross-module protocol: cms/views.py branches on them to word the webmaster
# alert, so consumers should import them rather than match string literals.
DETAIL_MISSING_SECRET = "missing-secret"
DETAIL_MISSING_SITE_KEY = "missing-site-key"

# Hostname shape: dot-separated labels of letters/digits, each label 1-63
# chars with no leading/trailing hyphen, at least two labels total. This is
# the shape browsers send in siteverify responses; anything else (schemes,
# ports, spaces, empty labels) must be rejected.
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)"
    r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


@dataclass(frozen=True)
class TurnstileResult:
    """Result of one Turnstile verification attempt.

    ``outcome`` is one of the categories documented in the module docstring.
    ``error_codes`` holds only Cloudflare's documented error-code strings
    (never message contents or the token itself).
    """

    outcome: str
    error_codes: tuple = ()
    hostname: str = ""
    detail: str = ""

    @property
    def ok(self):
        """True only for a verified ``success`` outcome.

        Note that ``disabled`` is also not ok: callers that must distinguish
        "Turnstile is off for this tenant" from "verification failed" should
        branch on ``outcome``. :func:`verify_for_site_config` returns
        ``disabled`` before any verification, so its callers only see real
        outcomes when the tenant is enabled.
        """
        return self.outcome == "success"


def is_valid_hostname(hostname):
    """Return True when ``hostname`` is a plausible bare hostname.

    The shape check itself is case-insensitive (it accepts ASCII letters in
    both cases); callers normally pass an already-lowercased value. Accepts
    a bare hostname only -- no scheme, path, port, spaces, or trailing dot.
    Used both for validating ``turnstile_allowed_hostnames`` entries and for
    checking Cloudflare's response hostname.
    """
    if not isinstance(hostname, str):
        return False
    return bool(_HOSTNAME_RE.match(hostname))


def normalize_hostname(value):
    """Normalize a configured hostname/URL to a bare lowercase hostname.

    Accepts a bare hostname, or a URL from which the hostname is extracted
    (scheme/port/path ignored). Strips surrounding whitespace and a single
    trailing dot. Returns an empty string when no usable hostname is present.
    """
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower()
    if not candidate:
        return ""
    if "://" in candidate or candidate.startswith("//"):
        try:
            parsed = urlparse(candidate)
            candidate = (parsed.hostname or "").strip().lower()
        except ValueError:
            # urlparse raises on malformed URLs with unclosed IPv6 brackets
            # (e.g. "http://[example.org"). Configured hostname fields are
            # free-form text, so treat an unparseable value as "no usable
            # hostname": callers skip empty normalizations, which fails closed.
            return ""
    # Strip a single trailing root dot ("example.org.").
    if candidate.endswith("."):
        candidate = candidate[:-1]
    # A bare "host:port" is not accepted; only URL forms are parsed above.
    return candidate


def get_permitted_hostnames(site_config):
    """Return the normalized hostnames this tenant serves the contact form from.

    Explicit tenant configuration only: ``domain_name``, the hostname of
    ``canonical_url`` when set, and entries of ``turnstile_allowed_hostnames``
    (one per line). Deliberately NO automatic ``www.`` variants and NO
    ``settings.ALLOWED_HOSTS`` contribution -- that list serves a different
    purpose and may contain hosts that are not public contact-form domains.
    A tenant served on ``www.example.org`` adds it explicitly via
    ``turnstile_allowed_hostnames`` (see docs/turnstile-contact-protection.md).
    """
    hostnames = []
    seen = set()

    def _add(candidate):
        normalized = normalize_hostname(candidate)
        if normalized and normalized not in seen:
            seen.add(normalized)
            hostnames.append(normalized)

    _add(getattr(site_config, "domain_name", "") or "")
    _add(getattr(site_config, "canonical_url", "") or "")
    for line in (
        getattr(site_config, "turnstile_allowed_hostnames", "") or ""
    ).splitlines():
        _add(line)
    return hostnames


def _error_codes_from(data):
    """Extract documented error-code strings from a parsed siteverify body.

    Tolerant of any body shape: non-dict bodies, a missing or non-list
    ``error-codes`` key, and non-string entries all yield ``()``.
    """
    if not isinstance(data, dict):
        return ()
    codes = data.get("error-codes")
    if not isinstance(codes, list):
        return ()
    return tuple(code for code in codes if isinstance(code, str))


def _result_from_siteverify_data(data):
    """Map a parsed siteverify JSON body onto an outcome, strictly."""
    if not isinstance(data, dict):
        return TurnstileResult(outcome="service-error", detail="malformed-response")

    codes = _error_codes_from(data)

    if data.get("success") is not True:
        if "timeout-or-duplicate" in codes:
            return TurnstileResult(outcome="expired-or-duplicate", error_codes=codes)
        if _INVALID_TOKEN_CODES & set(codes):
            return TurnstileResult(outcome="invalid-token", error_codes=codes)
        if _CONFIGURATION_ERROR_CODES & set(codes):
            return TurnstileResult(outcome="configuration-error", error_codes=codes)
        if _SERVICE_ERROR_CODES & set(codes):
            return TurnstileResult(outcome="service-error", error_codes=codes)
        # Unknown or absent error codes: treat as an invalid token attempt so
        # junk responses are never accepted.
        return TurnstileResult(outcome="invalid-token", error_codes=codes)

    # success is the boolean True: require a usable hostname.
    hostname = normalize_hostname(data.get("hostname"))
    if not is_valid_hostname(hostname):
        return TurnstileResult(
            outcome="invalid-response",
            error_codes=codes,
            detail="missing-or-malformed-hostname",
        )
    return TurnstileResult(outcome="success", error_codes=codes, hostname=hostname)


def verify_token(token, *, secret, remote_ip=None, timeout=None):
    """Verify one Turnstile token against Cloudflare's siteverify endpoint.

    Returns a :class:`TurnstileResult`. Never raises for expected failures
    (network errors, timeouts, malformed responses all map to outcomes).
    Logs diagnostic categories, Cloudflare error codes, and HTTP status codes
    only -- never the token, secret, response bodies, or message contents.
    """
    if timeout is None:
        timeout = DEFAULT_VERIFY_TIMEOUT

    payload = {"response": token or "", "secret": secret}
    if remote_ip:
        payload["remoteip"] = remote_ip

    try:
        response = requests.post(
            TURNSTILE_SITEVERIFY_URL, data=payload, timeout=timeout
        )
    except requests.exceptions.Timeout:
        logger.warning("Turnstile verification timed out after %ss", timeout)
        return TurnstileResult(outcome="timeout")
    except requests.exceptions.RequestException as exc:
        # Log the exception class only: requests exception strings can embed
        # the request URL/payload fragments.
        logger.warning("Turnstile verification network error (%s)", type(exc).__name__)
        return TurnstileResult(outcome="service-error", detail="network-error")

    if response.status_code != 200:
        logger.warning("Turnstile verification returned HTTP %s", response.status_code)
        # Cloudflare reports credential problems (missing-input-secret /
        # invalid-input-secret) with HTTP 400, so the body is still parsed
        # and documented credential codes route to configuration-error --
        # otherwise a broken deployment secret could never raise the
        # webmaster alert. Any other non-200 status, an unparseable body,
        # or codes outside the credential set remain service errors.
        try:
            data = response.json()
        except ValueError:
            data = None
        codes = _error_codes_from(data)
        if _CONFIGURATION_ERROR_CODES & set(codes):
            return TurnstileResult(
                outcome="configuration-error",
                error_codes=codes,
                detail=f"http-{response.status_code}",
            )
        return TurnstileResult(
            outcome="service-error", detail=f"http-{response.status_code}"
        )

    try:
        data = response.json()
    except ValueError:
        logger.warning("Turnstile verification returned malformed JSON")
        return TurnstileResult(outcome="service-error", detail="malformed-json")

    result = _result_from_siteverify_data(data)
    if result.outcome != "success":
        logger.warning(
            "Turnstile verification failed: category=%s codes=%s",
            result.outcome,
            ",".join(result.error_codes) or "none",
        )
    return result


def verify_for_site_config(token, site_config, *, secret, remote_ip=None, timeout=None):
    """Verify a token for one tenant, enforcing enablement and hostnames.

    Returns a :class:`TurnstileResult` whose outcome may additionally be
    ``disabled`` (tenant has Turnstile off -- no secret read, no network
    call) or ``configuration-error`` (enabled, but the site key or secret is
    not configured -- never falls through to success).
    """
    if not getattr(site_config, "turnstile_contact_enabled", False):
        return TurnstileResult(outcome="disabled")

    if not secret:
        logger.error(
            "Turnstile is enabled but no secret key is configured "
            "(settings.CLOUDFLARE_TURNSTILE_SECRET_KEY)"
        )
        return TurnstileResult(
            outcome="configuration-error", detail=DETAIL_MISSING_SECRET
        )
    # Mirrors SiteConfiguration.turnstile_site_key_configured; deliberately
    # an inline getattr check because this module is framework-light and
    # callers (including tests) may pass plain stubs without model properties.
    if not (getattr(site_config, "turnstile_site_key", "") or "").strip():
        logger.error("Turnstile is enabled but no site key is configured")
        return TurnstileResult(
            outcome="configuration-error", detail=DETAIL_MISSING_SITE_KEY
        )

    result = verify_token(token, secret=secret, remote_ip=remote_ip, timeout=timeout)
    if not result.ok:
        return result

    permitted = get_permitted_hostnames(site_config)
    if result.hostname not in permitted:
        # The normalized hostname is safe to log (it is a hostname, not a
        # token or secret) and identifies the misconfigured tenant config.
        logger.warning(
            "Turnstile token verified for unpermitted hostname %r", result.hostname
        )
        return TurnstileResult(
            outcome="hostname-mismatch",
            error_codes=result.error_codes,
            hostname=result.hostname,
        )
    return result
