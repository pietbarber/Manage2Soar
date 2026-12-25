"""Unit tests for the reusable Turnstile verification module (issue #1099).

All HTTP is mocked at ``utils.turnstile.requests.post``: no test in this
file (or anywhere else) ever reaches live Cloudflare. Cloudflare's test
siteverify responses are reproduced here as plain dicts.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.test import override_settings

from utils.turnstile import (
    DEFAULT_VERIFY_TIMEOUT,
    TURNSTILE_OUTCOMES,
    TURNSTILE_SITEVERIFY_URL,
    get_permitted_hostnames,
    is_valid_hostname,
    normalize_hostname,
    verify_for_site_config,
    verify_token,
)


def _siteverify_response(payload, status_code=200):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    return response


def _ok_payload(hostname="example.org"):
    return {
        "success": True,
        "challenge_ts": "2026-01-01T00:00:00Z",
        "hostname": hostname,
    }


def _failure_payload(*codes):
    return {"success": False, "error-codes": list(codes)}


def _site_config(
    *,
    enabled=False,
    site_key="",
    domain_name="",
    canonical_url="",
    allowed="",
):
    """A stand-in for SiteConfiguration.

    Deliberately a SimpleNamespace: this module must stay framework-light,
    and the SiteConfiguration singleton check makes two saved rows impossible
    in tests. Two tenants are represented by two stubs.
    """
    return SimpleNamespace(
        turnstile_contact_enabled=enabled,
        turnstile_site_key=site_key,
        domain_name=domain_name,
        canonical_url=canonical_url,
        turnstile_allowed_hostnames=allowed,
    )


# ---------------------------------------------------------------------------
# verify_token: request shape
# ---------------------------------------------------------------------------


def test_verify_token_success_request_shape():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload()),
    ) as post:
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.ok
    assert result.outcome == "success"
    assert result.hostname == "example.org"

    args, kwargs = post.call_args
    assert args[0] == TURNSTILE_SITEVERIFY_URL
    assert kwargs["data"] == {
        "response": "visitor-token",
        "secret": "deployment-secret",
    }
    assert kwargs["timeout"] == DEFAULT_VERIFY_TIMEOUT


def test_verify_token_includes_remote_ip_and_custom_timeout():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload()),
    ) as post:
        result = verify_token(
            "visitor-token",
            secret="deployment-secret",
            remote_ip="203.0.113.10",
            timeout=2.5,
        )

    assert result.ok
    _, kwargs = post.call_args
    assert kwargs["data"]["remoteip"] == "203.0.113.10"
    assert kwargs["timeout"] == 2.5


def test_verify_token_empty_token_sent_as_empty_string():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_failure_payload("missing-input-response")),
    ) as post:
        result = verify_token("", secret="deployment-secret")

    assert result.outcome == "invalid-token"
    _, kwargs = post.call_args
    assert kwargs["data"]["response"] == ""


# ---------------------------------------------------------------------------
# verify_token: documented error-code classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "codes,expected",
    [
        (["missing-input-response"], "invalid-token"),
        (["invalid-input-response"], "invalid-token"),
        (["timeout-or-duplicate"], "expired-or-duplicate"),
        (["missing-input-secret"], "configuration-error"),
        (["invalid-input-secret"], "configuration-error"),
        (["bad-request"], "service-error"),
        (["internal-error"], "service-error"),
        # Unknown or absent codes fail closed to an invalid-token rejection;
        # junk responses are never accepted as success.
        (["some-future-cloudflare-code"], "invalid-token"),
        ([], "invalid-token"),
    ],
)
def test_verify_token_error_code_classification(codes, expected):
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_failure_payload(*codes)),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == expected
    assert not result.ok


@pytest.mark.parametrize(
    "success_value",
    ["true", 1, "True", "yes", 0, None],
)
def test_verify_token_success_must_be_boolean_true(success_value):
    payload = {"success": success_value, "hostname": "example.org"}
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(payload),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert not result.ok
    assert result.outcome == "invalid-token"


def test_verify_token_missing_success_key_is_rejected():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response({"error-codes": []}),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert not result.ok
    assert result.outcome == "invalid-token"


@pytest.mark.parametrize(
    "hostname",
    [
        None,
        "",
        "   ",
        "example",  # single label
        "not a hostname",  # space
        "example..org",  # empty label
        "-lead.example.org",  # leading hyphen label
        "example-.org",  # trailing hyphen label
        42,
        [],
    ],
)
def test_verify_token_success_requires_valid_hostname(hostname):
    payload = {"success": True, "hostname": hostname}
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(payload),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert not result.ok
    assert result.outcome == "invalid-response"
    assert result.detail == "missing-or-malformed-hostname"


def test_verify_token_success_hostname_is_normalized():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload("Example.ORG.")),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.ok
    assert result.hostname == "example.org"


# ---------------------------------------------------------------------------
# verify_token: transport failures
# ---------------------------------------------------------------------------


def test_verify_token_timeout():
    with patch(
        "utils.turnstile.requests.post", side_effect=requests.exceptions.Timeout
    ) as post:
        result = verify_token("visitor-token", secret="deployment-secret", timeout=1.5)

    assert result.outcome == "timeout"
    assert not result.ok
    assert post.call_args.kwargs["timeout"] == 1.5


def test_verify_token_network_error_is_service_error(caplog):
    secret = "super-secret-value"
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            side_effect=requests.exceptions.ConnectionError(
                f"connection refused while sending secret {secret}"
            ),
        ):
            result = verify_token("visitor-token", secret=secret)

    assert result.outcome == "service-error"
    assert result.detail == "network-error"
    # The exception class name is logged, never the exception message
    # (which could embed request details) nor the secret.
    assert "ConnectionError" in caplog.text
    assert secret not in caplog.text


def test_verify_token_non_200_is_service_error():
    response = _siteverify_response({}, status_code=503)
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "http-503"


@pytest.mark.parametrize("code", ["missing-input-secret", "invalid-input-secret"])
def test_verify_token_non_200_credential_codes_are_configuration_error(code):
    # Real Cloudflare reports credential errors with HTTP 400 and the code
    # in the body; these must classify as configuration-error so the
    # webmaster alert path can fire in production.
    response = _siteverify_response(
        {"success": False, "error-codes": [code]}, status_code=400
    )
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "configuration-error"
    assert result.error_codes == (code,)
    assert result.detail == "http-400"
    assert not result.ok


def test_verify_token_non_200_non_credential_codes_stay_service_error():
    response = _siteverify_response(
        {"success": False, "error-codes": ["bad-request"]}, status_code=400
    )
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "http-400"


def test_verify_token_non_200_unparseable_body_is_service_error():
    response = MagicMock()
    response.status_code = 400
    response.json.side_effect = ValueError("not json")
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "http-400"


def test_verify_token_non_200_non_dict_body_is_service_error():
    response = _siteverify_response("not a dict", status_code=400)
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "http-400"


def test_verify_token_malformed_json_is_service_error():
    response = MagicMock()
    response.status_code = 200
    response.json.side_effect = ValueError("not json")
    with patch("utils.turnstile.requests.post", return_value=response):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "malformed-json"


@pytest.mark.parametrize("payload", [None, ["success"], "string", 42])
def test_verify_token_non_dict_json_is_service_error(payload):
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(payload),
    ):
        result = verify_token("visitor-token", secret="deployment-secret")

    assert result.outcome == "service-error"
    assert result.detail == "malformed-response"


def test_verify_token_logs_never_contain_secret_or_token(caplog):
    secret = "deployment-secret-value"
    token = "visitor-token-value"
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            return_value=_siteverify_response(
                _failure_payload("invalid-input-response")
            ),
        ):
            result = verify_token(token, secret=secret)

    assert result.outcome == "invalid-token"
    assert secret not in caplog.text
    assert token not in caplog.text
    # The diagnostic category and the documented code are logged.
    assert "invalid-token" in caplog.text
    assert "invalid-input-response" in caplog.text


# ---------------------------------------------------------------------------
# is_valid_hostname / normalize_hostname
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hostname",
    [
        "example.org",
        "www.example.org",
        "test-club.example.org",
        "123.example.org",
        "a.co.uk",
        "xn--mnch-hfa.example.com",
    ],
)
def test_is_valid_hostname_accepts(hostname):
    assert is_valid_hostname(hostname)


@pytest.mark.parametrize(
    "hostname",
    [
        "",
        "example",  # single label
        "localhost",
        "-example.org",
        "example-.org",
        "ex..ample.org",
        "exa mple.org",
        "example.org.",  # trailing root dot
        "http://example.org",
        "example.org:443",
        "example.org/path",
        "a" * 64 + ".org",  # label longer than 63 chars
        "a" * 250 + ".org",  # total longer than 253 chars
        None,
        42,
        [],
    ],
)
def test_is_valid_hostname_rejects(hostname):
    assert not is_valid_hostname(hostname)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("  Example.ORG  ", "example.org"),
        ("https://Example.org/path?q=1#frag", "example.org"),
        ("//Club.Example.org", "club.example.org"),
        ("http://example.org:8443/x", "example.org"),
        ("example.org.", "example.org"),
        # Bare host:port is NOT parsed as a URL; it stays as-is and fails the
        # hostname regex rather than being silently accepted.
        ("example.org:8080", "example.org:8080"),
        # Malformed URLs with unclosed IPv6 brackets make urlparse raise
        # ValueError; normalization must fail closed with "" instead.
        ("http://[", ""),
        ("https://[example.org", ""),
        ("//[", ""),
        ("http://[example.org", ""),
        ("", ""),
        ("   ", ""),
        (None, ""),
        (42, ""),
    ],
)
def test_normalize_hostname(value, expected):
    normalized = normalize_hostname(value)
    assert normalized == expected
    # Empty normalizations and bare host:port forms are deliberately NOT
    # valid hostnames; everything else must pass the hostname regex.
    if expected and ":" not in expected:
        assert is_valid_hostname(normalized)
    else:
        assert not is_valid_hostname(normalized)


# ---------------------------------------------------------------------------
# Error-code extraction and outcome vocabulary: wrong shapes never crash
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "codes_field,expected_codes",
    [
        ("not-a-list", ()),
        ({"a": 1}, ()),
        (None, ()),
        ([], ()),
        # Non-string entries are filtered out; the isinstance check is
        # load-bearing because unhashable junk would otherwise raise when
        # the codes are intersected with the documented code sets.
        ([123, None, ["nested"]], ()),
        (["timeout-or-duplicate", 42], ("timeout-or-duplicate",)),
        (["invalid-input-response", 42], ("invalid-input-response",)),
    ],
)
def test_verify_token_tolerates_wrong_shaped_error_codes(codes_field, expected_codes):
    body = {"success": False, "error-codes": codes_field}
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(body),
    ):
        result = verify_token("tok", secret="secret")
    # Wrong-shaped junk must never be accepted as success and must never
    # crash the verification path.
    assert result.error_codes == expected_codes
    assert not result.ok
    assert result.outcome in TURNSTILE_OUTCOMES


def test_verify_token_discards_unknown_error_strings(caplog):
    unknown = "private-cloudflare-response-value"
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            return_value=_siteverify_response(_failure_payload(unknown)),
        ):
            result = verify_token("tok", secret="secret")

    assert result.outcome == "invalid-token"
    assert result.error_codes == ()
    assert unknown not in caplog.text


def test_verify_token_reports_unknown_codes_only_as_sanitized_marker(caplog):
    # When undocumented error codes were present but none were retained,
    # the failure log carries the fixed "unknown-codes=present" marker and
    # the result carries the boolean -- the raw strings never leave either.
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            return_value=_siteverify_response(
                _failure_payload("future-cloudflare-code", "another-unknown-code")
            ),
        ):
            result = verify_token("tok", secret="secret")

    assert result.error_codes == ()
    assert result.unknown_error_codes is True
    assert "unknown-codes=present" in caplog.text
    assert "future-cloudflare-code" not in caplog.text
    assert "another-unknown-code" not in caplog.text


def test_verify_token_success_has_no_unknown_codes_marker():
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload()),
    ):
        result = verify_token("tok", secret="secret")

    assert result.ok
    assert result.unknown_error_codes is False


def test_verify_token_success_with_unknown_codes_sets_sanitized_flag(caplog):
    # Cloudflare may attach undocumented error-codes to a success response.
    # The result must carry the boolean marker even on the success branch,
    # and the raw strings must never be logged.
    unknown = "future-cloudflare-code"
    body = dict(_ok_payload(), **{"error-codes": [unknown]})
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            return_value=_siteverify_response(body),
        ):
            result = verify_token("tok", secret="secret")

    assert result.ok
    assert result.unknown_error_codes is True
    assert unknown not in caplog.text


def test_verify_token_invalid_response_with_unknown_codes_sets_sanitized_flag(
    caplog,
):
    # Same propagation on the invalid-response branch (a success payload
    # whose hostname cannot be validated): the marker survives even though
    # the failure log only carries the sanitized suffix.
    unknown = "future-cloudflare-code"
    body = {
        "success": True,
        "hostname": "not a hostname",
        "error-codes": [unknown],
    }
    with caplog.at_level(logging.WARNING, logger="utils.turnstile"):
        with patch(
            "utils.turnstile.requests.post",
            return_value=_siteverify_response(body),
        ):
            result = verify_token("tok", secret="secret")

    assert result.outcome == "invalid-response"
    assert result.unknown_error_codes is True
    assert "unknown-codes=present" in caplog.text
    assert unknown not in caplog.text


def test_turnstile_outcomes_vocabulary_is_pinned():
    """Consumers key visitor messages off these outcome strings.

    Adding or renaming an outcome must update this set, the module
    docstring, and the visitor-message mapping in cms/views.py together.
    """
    assert TURNSTILE_OUTCOMES == frozenset(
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


# ---------------------------------------------------------------------------
# get_permitted_hostnames: explicit tenant configuration only
# ---------------------------------------------------------------------------


def test_get_permitted_hostnames_normalizes_and_dedupes():
    config = _site_config(
        domain_name="Example.ORG",
        canonical_url="https://Club.Example.ORG:8443/contact",
        allowed="www.example.org\nExample.ORG\nclub.example.org",
    )
    assert get_permitted_hostnames(config) == [
        "example.org",
        "club.example.org",
        "www.example.org",
    ]


def test_get_permitted_hostnames_empty_config():
    assert get_permitted_hostnames(_site_config()) == []


@override_settings(ALLOWED_HOSTS=["www.example.org", "cdn.example.net"])
def test_get_permitted_hostnames_ignores_allowed_hosts():
    config = _site_config(domain_name="example.org")
    permitted = get_permitted_hostnames(config)
    # No automatic www. variant and no ALLOWED_HOSTS contribution.
    assert permitted == ["example.org"]
    assert "www.example.org" not in permitted
    assert "cdn.example.net" not in permitted


# ---------------------------------------------------------------------------
# verify_for_site_config: two-tenant isolation and configuration errors
# ---------------------------------------------------------------------------


def test_verify_for_site_config_two_tenant_isolation():
    tenant_a = _site_config(enabled=True, site_key="sitekey-a", domain_name="a.example")
    tenant_b = _site_config(
        enabled=False, site_key="sitekey-b", domain_name="b.example"
    )

    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload("b.example")),
    ) as post:
        # Tenant A verifies with ITS secret and checks ITS hostname list:
        # a token for b.example is rejected under A.
        result_a = verify_for_site_config("token-a", tenant_a, secret="secret-a")
        assert result_a.outcome == "hostname-mismatch"
        assert result_a.hostname == "b.example"
        assert post.call_count == 1
        _, kwargs = post.call_args
        assert kwargs["data"]["secret"] == "secret-a"

        # Tenant B is disabled: no network call at all, and its own
        # site key/secret play no part.
        result_b = verify_for_site_config("token-b", tenant_b, secret="secret-a")
        assert result_b.outcome == "disabled"
        assert post.call_count == 1  # unchanged: B made zero calls

    # Toggling A's flag in both directions leaves B's result identical and
    # makes no calls for the disabled state.
    with patch("utils.turnstile.requests.post") as post:
        tenant_a.turnstile_contact_enabled = False
        assert (
            verify_for_site_config("token-a", tenant_a, secret="secret-a").outcome
            == "disabled"
        )
        assert (
            verify_for_site_config("token-b", tenant_b, secret="secret-a").outcome
            == "disabled"
        )
        assert post.call_count == 0

        tenant_a.turnstile_contact_enabled = True
        post.return_value = _siteverify_response(_ok_payload("a.example"))
        assert verify_for_site_config("token-a", tenant_a, secret="secret-a").ok
        assert (
            verify_for_site_config("token-b", tenant_b, secret="secret-a").outcome
            == "disabled"
        )
        assert post.call_count == 1  # only tenant A's verification


def test_verify_for_site_config_success_with_explicit_alias():
    config = _site_config(
        enabled=True,
        site_key="sitekey-test",
        domain_name="testclub.com",
        allowed="www.testclub.com",
    )
    with patch(
        "utils.turnstile.requests.post",
        return_value=_siteverify_response(_ok_payload("www.testclub.com")),
    ):
        result = verify_for_site_config("token", config, secret="secret")
    assert result.ok


def test_verify_for_site_config_missing_secret_makes_no_call():
    config = _site_config(
        enabled=True, site_key="sitekey-test", domain_name="a.example"
    )
    with patch("utils.turnstile.requests.post") as post:
        result = verify_for_site_config("token", config, secret="")

    assert result.outcome == "configuration-error"
    assert result.detail == "missing-secret"
    post.assert_not_called()


def test_verify_for_site_config_missing_site_key_makes_no_call():
    config = _site_config(enabled=True, site_key="  ", domain_name="a.example")
    with patch("utils.turnstile.requests.post") as post:
        result = verify_for_site_config("token", config, secret="secret")

    assert result.outcome == "configuration-error"
    assert result.detail == "missing-site-key"
    post.assert_not_called()


def test_verify_for_site_config_missing_site_key_precedes_missing_secret():
    config = _site_config(enabled=True, site_key="", domain_name="a.example")
    with patch("utils.turnstile.requests.post") as post:
        result = verify_for_site_config("token", config, secret="")

    assert result.outcome == "configuration-error"
    assert result.detail == "missing-site-key"
    post.assert_not_called()


def test_verify_for_site_config_disabled_reads_nothing_and_calls_nothing():
    config = _site_config(enabled=False, site_key="sitekey-a", domain_name="a.example")
    with patch("utils.turnstile.requests.post") as post:
        result = verify_for_site_config("token", config, secret="")

    assert result.outcome == "disabled"
    post.assert_not_called()


# ---------------------------------------------------------------------------
# TURNSTILE_VERIFY_TIMEOUT settings parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("7.5", 7.5),
        ("12", 12.0),
        ("0.5", 0.5),
        # Clamped to [0.5, 30].
        ("100", 30.0),
        ("0.1", 0.5),
        # Garbage, NaN/inf, and non-positive fall back to the 5s default.
        ("garbage", 5.0),
        ("", 5.0),
        ("nan", 5.0),
        ("inf", 5.0),
        ("-inf", 5.0),
        ("-3", 5.0),
        ("0", 5.0),
    ],
)
def test_parse_turnstile_verify_timeout(monkeypatch, raw, expected):
    from manage2soar.settings import _parse_turnstile_verify_timeout

    monkeypatch.setenv("TURNSTILE_VERIFY_TIMEOUT", raw)
    assert _parse_turnstile_verify_timeout() == expected
