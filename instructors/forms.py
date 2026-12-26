"""Forms for instruction reports, ground sessions and qualifications.

The lesson-score formsets are driven by ``instructors.views``, which builds
their initial data from ``TrainingLesson`` and writes the score rows itself.

``QualificationAssignForm.save`` does not save the form's instance. It and
``BulkQualificationAssignForm.save`` call ``update_or_create`` keyed on
member and qualification, so assigning a qualification that a member already
has a record for overwrites that record, and they set ``imported`` to False.
The bulk form does this for the selected members inside one transaction and
marks each as qualified. ``QualificationAssignForm.save`` ignores ``commit``.

``instructors.views`` imports ``TestBuilderForm`` from ``knowledgetest.forms``,
not the class of that name defined here.
"""

from datetime import date, timedelta

# TestBuilderForm: Form for creating written test templates
from django import forms
from django.forms import formset_factory
from tinymce.widgets import TinyMCE

from members.models import Member

from .models import (
    SCORE_CHOICES,
    ClubQualificationType,
    GroundInstruction,
    InstructionReport,
    MemberQualification,
    SyllabusDocument,
    TrainingLesson,
)


class TestBuilderForm(forms.Form):
    pass_percentage = forms.DecimalField(
        max_digits=5,
        decimal_places=2,
        initial=100,
        help_text="Minimum % score required to pass",
    )

    student = forms.ModelChoiceField(
        queryset=Member.objects.filter(is_active=True),
        help_text="Who should take this test",
        widget=forms.Select(attrs={"class": "form-select"}),
    )


####################################################
# InstructionReportForm
#
# A ModelForm for creating and editing an InstructionReport.
# Fields:
# - report_text: HTML summary of the session (TinyMCE widget).
# - simulator: Boolean flag for simulator sessions.
####################################################


class InstructionReportForm(forms.ModelForm):
    class Meta:
        model = InstructionReport
        fields = ["report_text", "simulator"]
        widgets = {
            "report_text": TinyMCE(
                attrs={"cols": 80, "rows": 10, "class": "form-control"}
            ),
            "simulator": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


####################################################
# LessonScoreSimpleForm
#
# A simple Form to capture a single lesson score entry.
# Fields:
# - lesson: Hidden ModelChoiceField for TrainingLesson.
# - score: Select field for SCORE_CHOICES with optional blank.
####################################################


class LessonScoreSimpleForm(forms.Form):
    lesson = forms.ModelChoiceField(
        queryset=TrainingLesson.objects.all(), widget=forms.HiddenInput()
    )
    score = forms.ChoiceField(
        choices=[("", "---------")] + SCORE_CHOICES,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


####################################################
# LessonScoreSimpleFormSet
#
# A FormSet factory for LessonScoreSimpleForm with no extra forms.
####################################################


LessonScoreSimpleFormSet = formset_factory(LessonScoreSimpleForm, extra=0)


####################################################
# GroundInstructionForm
#
# A ModelForm for logging a ground instruction session.
# Fields:
# - date: Date of session (HTML date input).
# - location: Optional location text.
# - duration: Text input parsed into timedelta.
# - notes: HTMLField for detailed notes (TinyMCE widget).
####################################################


class GroundInstructionForm(forms.ModelForm):
    class Meta:
        model = GroundInstruction
        fields = ["date", "location", "duration", "notes"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "location": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Location of instruction",
                }
            ),
            "duration": forms.TextInput(
                attrs={"class": "form-control", "placeholder": "HH:MM or HH:MM:SS"}
            ),
            "notes": TinyMCE(attrs={"rows": 6, "class": "form-control"}),
        }

    def clean_duration(self):
        val = self.cleaned_data.get("duration")

        if isinstance(val, str):
            try:
                parts = val.split(":")
                if len(parts) == 2:
                    hours, minutes = map(int, parts)
                    seconds = 0
                elif len(parts) == 3:
                    hours, minutes, seconds = map(int, parts)
                else:
                    raise ValueError
                return timedelta(hours=hours, minutes=minutes, seconds=seconds)
            except ValueError:
                raise forms.ValidationError(
                    "Enter duration in HH:MM or HH:MM:SS format."
                )
        elif isinstance(val, timedelta):
            return val
        elif not val:
            return None

        raise forms.ValidationError("Invalid format for duration.")


####################################################
# GroundLessonScoreSimpleForm
#
# A simple Form to capture a ground lesson score.
# Fields:
# - lesson: Hidden integer field for lesson ID.
# - score: Select field for SCORE_CHOICES with optional blank.
####################################################


class GroundLessonScoreSimpleForm(forms.Form):
    lesson = forms.IntegerField(widget=forms.HiddenInput())
    score = forms.ChoiceField(
        choices=[("", "---------")] + SCORE_CHOICES,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


####################################################
# SyllabusDocumentForm
#
# A ModelForm for editing SyllabusDocument entries.
# Fields:
# - title: Document title.
# - content: HTML content (TinyMCE widget).
####################################################


class SyllabusDocumentForm(forms.ModelForm):
    class Meta:
        model = SyllabusDocument
        fields = ["title", "content"]


####################################################
# GroundLessonScoreFormSet
#
# A FormSet factory for GroundLessonScoreSimpleForm with no extra forms.
####################################################


GroundLessonScoreFormSet = formset_factory(
    GroundLessonScoreSimpleForm,
    extra=0,
    can_delete=False,
    validate_min=False,
    validate_max=False,
)

####################################################
# QualificationAssignForm
#
# A ModelForm for assigning or updating a MemberQualification.
# Custom init to store instructor and student context.
# Overrides save() to update_or_create qualification record.
####################################################


class QualificationAssignForm(forms.ModelForm):
    class Meta:
        model = MemberQualification
        fields = [
            "qualification",
            "is_qualified",
            "expiration_date",
            "date_awarded",
            "notes",
        ]
        widgets = {
            "expiration_date": forms.DateInput(attrs={"type": "date"}),
            "date_awarded": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, instructor=None, student=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instructor = instructor
        self.student = student
        self.fields["date_awarded"].label = "Date Awarded (optional)"
        self.fields["expiration_date"].label = "Expiration Date (optional)"

        # Filter out obsolete qualifications from the dropdown
        self.fields["qualification"].queryset = ClubQualificationType.objects.filter(
            is_obsolete=False
        ).order_by("name")

    from datetime import date  # at the top of forms.py

    def save(self, commit=True):
        date_awarded = self.cleaned_data.get("date_awarded") or date.today()

        instance, _ = MemberQualification.objects.update_or_create(
            member=self.student,
            qualification=self.cleaned_data["qualification"],
            defaults={
                "is_qualified": self.cleaned_data["is_qualified"],
                "expiration_date": self.cleaned_data["expiration_date"],
                "date_awarded": date_awarded,
                "notes": self.cleaned_data["notes"],
                "instructor": self.instructor,
                "imported": False,
            },
        )
        return instance


####################################################
# BulkQualificationAssignForm
#
# A form for assigning a single qualification to multiple members at once.
# Used by the safety officer to record attendance for mandatory meetings
# (e.g., annual safety meeting) without clicking through each member
# individually.
#
# Fields:
# - qualification: Qualification type to assign.
# - date_awarded: Date the qualification was earned (defaults to today).
# - expiration_date: Optional expiration date.
# - notes: Optional notes for all awarded records.
# - members: Multiple-choice checkbox list of active members.
#
# Methods:
# - save(instructor): Iterates over the selected members and uses
#   per-member create/update logic (update_or_create) to ensure
#   each MemberQualification is created or updated as needed.
####################################################


class BulkQualificationAssignForm(forms.Form):
    qualification = forms.ModelChoiceField(
        queryset=ClubQualificationType.objects.filter(is_obsolete=False).order_by(
            "name"
        ),
        label="Qualification",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    date_awarded = forms.DateField(
        initial=date.today,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        label="Date Awarded",
    )

    expiration_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
        label="Expiration Date (optional)",
    )

    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "class": "form-control"}),
        label="Notes (optional)",
    )

    members = forms.ModelMultipleChoiceField(
        queryset=Member.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label="Members",
        error_messages={"required": "Please select at least one member."},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from members.utils.membership import get_active_membership_statuses

        active_statuses = get_active_membership_statuses()
        self.fields["members"].queryset = Member.objects.filter(
            membership_status__in=active_statuses
        ).order_by("last_name", "first_name")

    def save(self, instructor):
        """Create MemberQualification records for all selected members.

        Uses update_or_create for each member to ensure accurate counting
        and consistency with the established codebase pattern for qualification updates.

        This approach is slightly less performant than bulk operations but
        provides accurate create/update counts and handles race conditions
        gracefully. Given the typical use case (recording ~100 members at
        annual safety meetings), the performance difference is negligible
        compared to the benefits of accuracy and idempotency.

        Returns:
            tuple: (created_count, updated_count)
        """
        from django.db import transaction

        qualification = self.cleaned_data["qualification"]
        date_awarded = self.cleaned_data["date_awarded"]
        expiration_date = self.cleaned_data.get("expiration_date")
        notes = self.cleaned_data.get("notes", "")
        members = self.cleaned_data["members"]

        created_count = 0
        updated_count = 0

        with transaction.atomic():
            for member in members:
                _, created = MemberQualification.objects.update_or_create(
                    member=member,
                    qualification=qualification,
                    defaults={
                        "is_qualified": True,
                        "date_awarded": date_awarded,
                        "expiration_date": expiration_date,
                        "notes": notes,
                        "instructor": instructor,
                        "imported": False,
                    },
                )
                if created:
                    created_count += 1
                else:
                    updated_count += 1

        return created_count, updated_count
