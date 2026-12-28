"""Django admin registration for newsletter models.

This is an interim back office for superusers/staff; day-to-day editorial
work is meant to happen in the web UI (issue #1235, epic #1212), and
publication *configuration* is webmaster-only there. Admin access remains
gated by Django's standard staff + model-permission checks; the
newsletter-specific authorization helpers in ``newsletters.authorization``
govern the web UI, not this screen.
"""

from django import forms
from django.contrib import admin
from django.db import models
from tinymce.widgets import TinyMCE

from .forms import NEWSLETTER_RICH_TINYMCE_MCE_ATTRS
from .models import (
    NewsletterImportBatch,
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
)


class NewsletterPublicationAdminForm(forms.ModelForm):
    """Admin form matching the web configuration UI's rich-text editing.

    ``intro_content`` uses the same TinyMCE configuration as
    ``NewsletterPublicationConfigForm`` (only what the server-side
    sanitizer keeps survives), so the interim admin screen does not offer
    a plainer editor than the web UI it stands in for.
    """

    class Meta:
        model = NewsletterPublication
        fields = "__all__"
        widgets = {
            "intro_content": TinyMCE(
                attrs={"class": "form-control"},
                mce_attrs=NEWSLETTER_RICH_TINYMCE_MCE_ATTRS,
            ),
        }


class NewsletterIssueSourceInline(admin.TabularInline):
    model = NewsletterIssueSource
    extra = 0
    readonly_fields = (
        "bucket",
        "object_key",
        "cms_document_id",
        "cms_page_slug",
        "content_sha256",
        "batch",
    )

    def has_add_permission(self, request, obj=None):
        # Provenance rows are written by the import tooling only.
        return False


@admin.register(NewsletterPublication)
class NewsletterPublicationAdmin(admin.ModelAdmin):
    form = NewsletterPublicationAdminForm
    list_display = ("display_name", "page", "enabled", "updated_at")
    list_filter = ("enabled",)
    search_fields = ("display_name", "page__title", "page__slug")
    readonly_fields = ("created_at", "updated_at")


@admin.register(NewsletterIssue)
class NewsletterIssueAdmin(admin.ModelAdmin):
    list_display = (
        "__str__",
        "publication",
        "edition_order",
        "status",
        "published_at",
        "updated_at",
    )
    list_filter = ("status", "publication", "year")
    search_fields = ("headline", "edition_label", "publication__display_name")
    ordering = ("-year", "-month", "-edition_order")
    # The admin's default FileField widget extends ClearableFileInput, which
    # probes value.url while rendering an existing file; the private
    # newsletters storage raises NotImplementedError from url(), so the
    # change form must use a plain FileInput (issue #1235 review).
    formfield_overrides = {
        models.FileField: {"widget": forms.FileInput},
    }
    autocomplete_fields = ("publication",)
    readonly_fields = (
        "created_by",
        "updated_by",
        "published_by",
        "published_at",
        "created_at",
        "updated_at",
    )
    inlines = [NewsletterIssueSourceInline]


@admin.register(NewsletterImportBatch)
class NewsletterImportBatchAdmin(admin.ModelAdmin):
    list_display = ("label", "imported_at", "imported_by")
    search_fields = ("label", "notes")
    readonly_fields = ("imported_at",)
