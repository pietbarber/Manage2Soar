"""URL route for the analytics dashboard, included at ``analytics/``."""

from django.urls import path

from .views import dashboard

app_name = "analytics"
urlpatterns = [
    path("", dashboard, name="dashboard"),
]
