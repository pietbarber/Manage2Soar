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

from .forms import NewsletterTinyMCE, newsletter_rich_mce_attrs
from .models import (
    NewsletterImportBatch,
    NewsletterIssue,
    NewsletterIssueSource,
    NewsletterPublication,
)
from .storage_cleanup import schedule_logo_deletion


class NewsletterPublicationAdminForm(forms.ModelForm):
    """Admin form matching the web configuration UI's rich-text editing.

    ``intro_content`` uses the same TinyMCE configuration as
    ``NewsletterPublicationConfigForm`` (only what the server-side
    sanitizer keeps survives), so the interim admin screen does not offer
    a plainer editor than the web UI it stands in for. The intro widget is
    replaced per instance by :meth:`NewsletterPublicationAdmin.get_form`
    so admin uploads target the gated publication-scoped endpoint.
    """

    class Meta:
        model = NewsletterPublication
        fields = "__all__"
        widgets = {
            # Class-level default; get_form replaces it with a per-row
            # widget carrying this publication's gated upload URL (or no
            # image button at all on the add form).
            "intro_content": NewsletterTinyMCE(
                attrs={"class": "form-control"},
                mce_attrs=newsletter_rich_mce_attrs(),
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

    def get_form(self, request, obj=None, change=False, **kwargs):
        """Retarget the intro widget's image uploads per publication row.

        The class-level widget config carries no upload endpoint; without
        this override the admin change form would fall back to the global
        ``TINYMCE_DEFAULT_CONFIG`` public upload URL (issue #1374 review).
        ``ModelAdmin`` caches forms per (user, object) key, so mutating
        the cached form's widget with this row's pk cannot leak across
        rows or requests. The signature mirrors ``ModelAdmin.get_form``
        (including ``change``) so the override stays compatible.
        """
        form = super().get_form(request, obj, change, **kwargs)
        form.base_fields["intro_content"].widget = NewsletterTinyMCE(
            attrs={"class": "form-control"},
            mce_attrs=newsletter_rich_mce_attrs(obj.pk if obj else None),
        )
        return form

    def save_model(self, request, obj, form, change):
        """Delete a replaced or cleared logo from public media storage.

        Mirrors the cleanup in ``newsletters.manage_views.configure_edit``
        so the interim admin screen does not leave orphaned logos fetchable
        at their old URLs. By the time this runs, form validation has
        already copied the uploaded/cleared logo onto ``obj``
        (``BaseModelForm._post_clean``), so the previous path is read from
        the database row, which is still unmodified until ``form.save()``.
        The deletion runs only after the save commits
        (``schedule_logo_deletion``), so a rolled-back save never loses
        the file its row still references.
        """
        old_logo_name = ""
        if change:
            old_logo_name = (
                type(obj)
                .objects.filter(pk=obj.pk)
                .values_list("logo", flat=True)
                .first()
                or ""
            )
        super().save_model(request, obj, form, change)
        new_logo_name = obj.logo.name if obj.logo else ""
        if old_logo_name and new_logo_name != old_logo_name:
            schedule_logo_deletion(old_logo_name)

    def delete_model(self, request, obj):
        """Delete the row and its logo file from public media storage.

        Same lifecycle promise as :meth:`save_model`: a deleted
        publication must not leave a logo fetchable at its old URL. The
        path is read before the row goes away, and the file deletion is
        deferred until the delete commits. (Issue PDFs are *not* deleted
        here: the retired-PDF recovery window governs those, and
        publications own no PDFs of their own.)
        """
        logo_name = obj.logo.name if obj.logo else ""
        super().delete_model(request, obj)
        if logo_name:
            schedule_logo_deletion(logo_name)

    def delete_queryset(self, request, queryset):
        """Bulk-delete variant: collect logo paths first, delete after.

        Django's default ``delete_queryset`` is a single-query delete that
        never calls :meth:`delete_model`, so the bulk changelist action
        needs its own cleanup. Each file deletion is deferred until the
        bulk delete commits (``schedule_logo_deletion``).
        """
        logo_names = [obj.logo.name for obj in queryset if obj.logo]
        super().delete_queryset(request, queryset)
        for logo_name in logo_names:
            schedule_logo_deletion(logo_name)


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
