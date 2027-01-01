"""Single-host middleware must allow kiosk re-authentication on CSRF-protected POSTs."""

import pytest
from django.contrib.auth import get_user_model
from django.http import HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.test import Client
from django.urls import path

from manage2soar.settings import MIDDLEWARE as PRIMARY_MIDDLEWARE
from manage2soar.settings_single_host import MIDDLEWARE as SINGLE_HOST_MIDDLEWARE

AUTH_CHAIN = [
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "axes.middleware.AxesMiddleware",
    "utils.middleware.KioskAutoLoginMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]


def test_single_host_middleware_matches_primary_auth_order():
    for middleware in (PRIMARY_MIDDLEWARE, SINGLE_HOST_MIDDLEWARE):
        assert [item for item in middleware if item in AUTH_CHAIN] == AUTH_CHAIN


def csrf_test_view(request):
    if request.method == "GET":
        get_token(request)
        return HttpResponse("CSRF cookie ready")
    return JsonResponse(
        {
            "username": request.user.username,
            "kiosk": request.session.get("is_kiosk_authenticated", False),
        }
    )


urlpatterns = [path("kiosk-csrf-check/", csrf_test_view)]


@pytest.mark.django_db
def test_kiosk_auto_login_accepts_valid_csrf_post_and_rejects_missing_token(settings):
    # Building the single-host middleware stack (applied below via the
    # ``settings`` fixture) imports ``whitenoise``, which the single-host
    # deployment pulls in via ansible but which is intentionally absent from
    # the primary/GCP ``requirements.txt``. Skip when it isn't installed
    # rather than failing on a missing environment-specific dependency.
    pytest.importorskip(
        "whitenoise",
        reason="whitenoise is a single-host-only dependency (installed by ansible), "
        "not part of the primary requirements.txt",
    )
    from members.models import KioskToken

    # Use the settings fixture (not @override_settings) so both changes are
    # undone together; mixing the two leaked ROOT_URLCONF into later tests.
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = SINGLE_HOST_MIDDLEWARE
    member = get_user_model().objects.create_user(
        username="single-host-kiosk",
        email="single-host-kiosk@example.com",
        password="testpass123!",
        first_name="Kiosk",
        last_name="User",
        is_staff=True,
        is_superuser=True,
    )
    token = KioskToken.objects.create(user=member, name="Single-host CSRF test")
    token.bind_device("test-fingerprint")

    client = Client(enforce_csrf_checks=True)
    url = "/kiosk-csrf-check/"
    assert client.get(url).status_code == 200
    csrf_token = client.cookies["csrftoken"].value
    client.cookies["kiosk_token"] = token.token
    client.cookies["kiosk_fingerprint"] = "test-fingerprint"

    # This POST is the first kiosk-authenticated request: login() rotates the
    # CSRF secret before CsrfViewMiddleware reads the original cookie secret.
    response = client.post(url, HTTP_X_CSRFTOKEN=csrf_token)
    assert response.status_code == 200
    assert response.json() == {"username": member.username, "kiosk": True}

    assert client.post(url).status_code == 403
