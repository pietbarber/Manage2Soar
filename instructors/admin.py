"""Django admin registrations for the instructors app.

``TrainingLesson``, ``TrainingPhase`` and ``SyllabusDocument`` use
``reversion``'s ``VersionAdmin``; the other models registered here use
``ModelAdmin``. Records saved here go through the ORM, so the receivers in
``instructors.signals`` run for them.

Qualification permission bundles are handled separately from the rest.
``QualificationPermissionGrantAdmin`` answers its permission hooks from
``is_active`` and ``is_superuser``, and its form offers the permissions named
in ``QUALIFICATION_ALLOWED_PERMISSIONS`` and the groups returned by
``eligible_qualification_groups``. For users who are not active superusers,
``ClubQualificationTypeAdmin`` drops ``permission_group`` from the changelist
and excludes it from the form. Where the field is shown, its choices are
groups that meet the same role-metadata conditions, have a grant row, hold at
least one allowed permission and hold none outside the allowed set.

``SPRReminderStateAdmin`` is read-only: it lists the instructors whose
reminder e-mails are failing first, and the rows are written by
``instructors.spr_reminders`` alone.
"""

from django import forms
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.db.models import F
from reversion.admin import VersionAdmin
from tinymce.models import HTMLField
from tinymce.widgets import TinyMCE

from utils.admin_helpers import AdminHelperMixin

from .models import (
    QUALIFICATION_ALLOWED_PERMISSIONS,
    ClubQualificationType,
    GroundInstruction,
    GroundLessonScore,
    InstructionReport,
    LessonScore,
    MemberQualification,
    QualificationPermissionGrant,
    SPRReminderState,
    SyllabusDocument,
    TrainingLesson,
    TrainingPhase,
)


def safe_qualification_permissions():
    """Return only explicitly approved qualification capabilities."""
    allowed = [
        (app_label, codename)
        for app_label, codename in (
            capability.split(".", 1) for capability in QUALIFICATION_ALLOWED_PERMISSIONS
        )
    ]
    query = Permission.objects.none()
    for app_label, codename in allowed:
        query = query | Permission.objects.filter(
            content_type__app_label=app_label,
            codename=codename,
        )
    return query


def eligible_qualification_groups():
    return Group.objects.filter(
        role_metadata__qualification_permission_bundle=True,
        role_metadata__is_builtin=False,
        role_metadata__is_protected=False,
        role_metadata__is_system_managed=False,
    ).order_by("name")


class QualificationPermissionGrantAdminForm(forms.ModelForm):
    class Meta:
        model = QualificationPermissionGrant
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["group"].queryset = eligible_qualification_groups()
        permissions = safe_qualification_permissions()
        self.fields["permission"].queryset = permissions.select_related(
            "content_type"
        ).order_by("content_type__app_label", "codename")


@admin.register(QualificationPermissionGrant)
class QualificationPermissionGrantAdmin(admin.ModelAdmin):
    form = QualificationPermissionGrantAdminForm
    list_display = ("group", "permission")
    list_filter = ("group", "permission__content_type__app_label")
    search_fields = ("group__name", "permission__codename", "permission__name")

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)


####################################################
# TrainingLessonAdmin
#
# Admin interface for TrainingLesson model using reversion.
# - list_display: 'code', 'title', 'far_requirement', 'pts_reference'
# - list_filter: 'far_requirement', 'pts_reference'
# - search_fields: 'code', 'title', 'description'
# - ordering: 'code'
####################################################


@admin.register(TrainingLesson)
class TrainingLessonAdmin(AdminHelperMixin, VersionAdmin):
    list_display = ("code", "title", "far_requirement", "pts_reference")
    list_filter = ("far_requirement", "pts_reference")
    search_fields = ("code", "title", "description")
    ordering = ("code",)

    admin_helper_message = "Training lessons: syllabus content for instruction. Edit lesson HTML carefully; used in student progress reports."


####################################################
# TrainingPhaseAdmin
#
# Admin interface for TrainingPhase model using reversion.
# - list_display: 'number', 'name'
# - ordering: 'number'
####################################################


@admin.register(TrainingPhase)
class TrainingPhaseAdmin(AdminHelperMixin, VersionAdmin):
    list_display = ("number", "name")
    ordering = ("number",)

    admin_helper_message = "Training phases: group lessons into phases; changing order affects syllabus structure."


####################################################
# SyllabusDocumentAdmin
#
# Admin interface for SyllabusDocument model using reversion.
# - list_display: 'slug', 'title'
# - search_fields: 'slug', 'title', 'content'
# - formfield_overrides: TinyMCE widget for HTMLField
####################################################


@admin.register(SyllabusDocument)
class SyllabusDocumentAdmin(AdminHelperMixin, VersionAdmin):
    list_display = ("slug", "title")
    search_fields = ("slug", "title", "content")
    formfield_overrides = {
        # apply only to HTMLField fields
        HTMLField: {
            "widget": TinyMCE(
                mce_attrs={
                    "relative_urls": False,  # prevent ugly ../../../ paths
                    "remove_script_host": True,
                    # disable URL conversion to preserve user input (fixes issue #207)
                    "convert_urls": False,
                }
            )
        },
    }

    admin_helper_message = "Syllabus docs: HTML documents used in training pages. Use TinyMCE for content edits."


####################################################
# LessonScoreInline
#
# Inline for editing LessonScore objects within InstructionReport admin.
# - model: LessonScore
# - extra: 0
####################################################


class LessonScoreInline(admin.TabularInline):
    model = LessonScore
    extra = 0


####################################################
# InstructionReportAdmin
#
# Admin interface for InstructionReport model.
# - list_display: 'student', 'instructor', 'report_date'
# - list_filter: 'report_date', 'instructor'
# - search_fields: 'student__last_name', 'instructor__last_name'
# - inlines: [LessonScoreInline]
####################################################


@admin.register(InstructionReport)
class InstructionReportAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = ("student", "instructor", "report_date")
    list_filter = ("report_date", "instructor")
    search_fields = ("student__last_name", "instructor__last_name")
    inlines = [LessonScoreInline]

    admin_helper_message = "Instruction reports: instructor evaluations for students. Reports are audited and used for qualifications."


####################################################
# LessonScoreAdmin
#
# Admin interface for LessonScore model.
# - list_display: 'report', 'lesson', 'score'
# - list_filter: 'lesson', 'score'
####################################################


@admin.register(LessonScore)
class LessonScoreAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = ("report", "lesson", "score")
    list_filter = ("lesson", "score")

    admin_helper_message = "Lesson scores: link training lessons to reports. Use inlines on reports for editing."


####################################################
# GroundLessonScoreInline
#
# Inline for editing GroundLessonScore objects within GroundInstruction admin.
# - model: GroundLessonScore
# - extra: 0
####################################################


class GroundLessonScoreInline(admin.TabularInline):
    model = GroundLessonScore
    extra = 0


####################################################
# GroundInstructionAdmin
#
# Admin interface for GroundInstruction model.
# - list_display: 'student', 'instructor', 'date', 'location', 'duration'
# - list_filter: 'date', 'instructor'
# - search_fields: student and instructor names
# - inlines: [GroundLessonScoreInline]
####################################################


@admin.register(GroundInstruction)
class GroundInstructionAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = ("student", "instructor", "date", "location", "duration")
    list_filter = ("date", "instructor")
    search_fields = (
        "student__first_name",
        "student__last_name",
        "instructor__first_name",
        "instructor__last_name",
    )
    inlines = [GroundLessonScoreInline]

    admin_helper_message = "Ground instruction: non-flight sessions such as briefings or simulator time. Records are used in progress calculations."


####################################################
# ClubQualificationTypeAdmin
#
# Admin interface for ClubQualificationType model.
# - list_display: 'code', 'name', 'applies_to', 'is_obsolete'
# - search_fields: 'code', 'name'
# - list_filter: 'applies_to', 'is_obsolete'
# - ordering: 'code'
####################################################


@admin.register(ClubQualificationType)
class ClubQualificationTypeAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "applies_to",
        "is_obsolete",
        "permission_group",
    )
    search_fields = ("code", "name")
    list_filter = ("applies_to", "is_obsolete")
    ordering = ("code",)

    def _can_manage_permission_group(self, request):
        """Keep qualification permission bundles in the bootstrap admin boundary."""
        return bool(
            request.user and request.user.is_active and request.user.is_superuser
        )

    def get_list_display(self, request):
        fields = super().get_list_display(request)
        if not self._can_manage_permission_group(request):
            return tuple(field for field in fields if field != "permission_group")
        return fields

    def get_form(self, request, obj=None, change=False, **kwargs):
        # Excluding the field from the form, rather than merely hiding its
        # widget, also makes a forged permission_group POST a no-op.  Django's
        # ModelForm then preserves the existing value when saving other fields.
        exclude = list(kwargs.pop("exclude", ()) or ())
        if not self._can_manage_permission_group(request):
            exclude.append("permission_group")
        kwargs["exclude"] = exclude
        return super().get_form(request, obj, change=change, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "permission_group":
            allowed_permission_ids = safe_qualification_permissions().values("pk")
            disallowed_permission_ids = Permission.objects.exclude(
                pk__in=allowed_permission_ids
            ).values("pk")
            kwargs["queryset"] = (
                Group.objects.filter(
                    qualificationpermissiongrant__isnull=False,
                    role_metadata__qualification_permission_bundle=True,
                    role_metadata__is_builtin=False,
                    role_metadata__is_protected=False,
                    role_metadata__is_system_managed=False,
                )
                .filter(permissions__in=allowed_permission_ids)
                .exclude(permissions__in=disallowed_permission_ids)
                .distinct()
                .order_by("name")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    admin_helper_message = "Qualification types: define club qualifications and tooltips. Updates affect member qualifications listings."


####################################################
# MemberQualificationAdmin
#
# Admin interface for MemberQualification model.
# - list_display: 'member', 'qualification', 'is_qualified', 'date_awarded', 'expiration_date', 'imported'
# - search_fields: 'member__username', 'qualification__code'
# - list_filter: 'is_qualified', 'imported', 'qualification__code'
# - autocomplete_fields: 'member', 'qualification', 'instructor'
####################################################


@admin.register(MemberQualification)
class MemberQualificationAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "member",
        "qualification",
        "is_qualified",
        "date_awarded",
        "expiration_date",
        "imported",
    )
    search_fields = ("member__username", "qualification__code")
    list_filter = ("is_qualified", "imported", "qualification__code")
    autocomplete_fields = ("member", "qualification", "instructor")

    admin_helper_message = "Member qualifications: assign or revoke qualifications for members. Prefer issuing via the training workflow."


class SPRReminderHasFailuresFilter(admin.SimpleListFilter):
    """Narrow the list to instructors with, or without, failures recorded."""

    title = "failures recorded"
    parameter_name = "has_failures"

    def lookups(self, request, model_admin):
        return (("yes", "Yes"), ("no", "No"))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(consecutive_failures__gt=0)
        if self.value() == "no":
            return queryset.filter(consecutive_failures=0)
        return queryset


@admin.register(SPRReminderState)
class SPRReminderStateAdmin(admin.ModelAdmin):
    """Read-only view of the e-mail failures recorded for SPR reminders.

    Nothing can be added, changed or deleted on these pages. A row still
    goes when its instructor is deleted: see ``has_delete_permission``. The
    list leaves out ``failed_address`` and cannot be searched by it; the
    address is shown on the row's own page only. Rows with a failure come
    first, the latest failure at the top, and those without follow:
    PostgreSQL would otherwise sort their empty ``last_failure_at`` before
    every date.
    """

    list_display = (
        "instructor",
        "consecutive_failures",
        "failure_permanent",
        "failure_error_class",
        "last_failure_at",
    )
    list_filter = (SPRReminderHasFailuresFilter, "failure_permanent")
    list_select_related = ("instructor",)
    ordering = (F("last_failure_at").desc(nulls_last=True), "instructor_id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        """Refuse deletion on this model's own pages, not elsewhere.

        Deleting a member in the admin asks every registered model whose
        rows would go with it for this permission, and refuses the whole
        deletion if one says no. Answering False everywhere would make any
        instructor with a row here impossible to delete. So the ordinary
        permission applies when the request is for another model's page.
        """
        match = request.resolver_match
        own_page = match is not None and (match.url_name or "").startswith(
            f"{self.opts.app_label}_{self.opts.model_name}_"
        )
        return False if own_page else super().has_delete_permission(request, obj)
