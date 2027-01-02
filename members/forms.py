"""Forms for member profiles, passwords and safety reports.

``MemberProfilePhotoForm.save`` replaces an uploaded photo with the output of
``generate_profile_thumbnails`` (a resized original plus medium and small
thumbnails) and, when committing, saves the member with ``update_fields``
limited to the photo fields. The processing runs during validation
(``clean_profile_photo``), so an image the processor rejects is a field error
on ``profile_photo`` and nothing has been written to storage for it.

``DirectRecipientPasswordResetForm`` and ``PasswordResetConfirmForm`` are the
form classes of the two password-reset views in ``members.views``; the second
saves with ``update_fields=["password"]``.

Forms for membership applications are in ``members.forms_applications``.
"""

import logging
from typing import Any

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.forms import SetPasswordForm as AuthSetPasswordForm
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.template import loader
from tinymce.widgets import TinyMCE

from utils.email import EmailMultiAlternatives, enforce_noreply_from_email

from .email_identity import email_matches, normalize_email
from .models import Biography, EmergencyContact, Member, SafetyReport
from .utils.image_processing import (
    ImageRejectedError,
    InvalidImageError,
    generate_profile_thumbnails,
)


def process_profile_photo_upload(photo, member_pk):
    """Return the three sizes for an uploaded photo, for use in form validation.

    Raises ``ValidationError`` for the two errors
    ``generate_profile_thumbnails`` raises about the image itself, so that a
    ``clean_profile_photo`` calling this reports them on the field. Any other
    error is unexpected and is left to propagate.
    """
    try:
        return generate_profile_thumbnails(photo)
    except InvalidImageError:
        # The exception text comes from the imaging library; log it and show
        # the person uploading a message without those details.
        logging.getLogger(__name__).warning(
            "Profile photo could not be processed "
            "(member=%s, size=%s, content_type=%s)",
            member_pk,
            photo.size,
            photo.content_type,
            exc_info=True,
        )
        raise ValidationError(
            "This image could not be processed. Please choose a different photo."
        )
    except ImageRejectedError as e:
        # This message is written for the person uploading to read.
        raise ValidationError(str(e))


#########################
# MemberProfilePhotoForm Class

# Form for uploading or updating a member's profile photo.
# Used in the member directory or personal settings.
# Automatically generates medium (200x200) and small (64x64) thumbnails.

# Meta:
# - model: Member
# - fields: only includes profile_photo


class MemberProfilePhotoForm(forms.ModelForm):
    class Meta:
        model = Member
        fields = ["profile_photo"]

    # Set by clean_profile_photo when a new photo passes processing.
    _thumbnails = None

    def clean_profile_photo(self):
        """Process a newly uploaded photo, so a rejected one is a field error.

        The three sizes are generated here and kept for ``save``. Doing it
        during validation means a photo the processor rejects never reaches
        storage and the member's existing photo is left as it was.
        """
        self._thumbnails = None
        photo = self.cleaned_data.get("profile_photo")
        if isinstance(photo, UploadedFile):
            self._thumbnails = process_profile_photo_upload(photo, self.instance.pk)
        return photo

    def save(self, commit=True):
        """
        Save the profile photo and its thumbnails.

        Stores the resized original with the medium (200x200) and small
        (64x64) square thumbnails that ``clean_profile_photo`` generated.
        """
        instance = super().save(commit=False)

        if self._thumbnails:
            uploaded_file = self.cleaned_data["profile_photo"]

            # Replace the upload with the processed version for consistency
            instance.profile_photo.save(
                uploaded_file.name, self._thumbnails["original"], save=False
            )

            # Upload path functions add the directory prefix
            instance.profile_photo_medium.save(
                uploaded_file.name, self._thumbnails["medium"], save=False
            )
            instance.profile_photo_small.save(
                uploaded_file.name, self._thumbnails["small"], save=False
            )

        if commit and self.changed_data:
            update_fields = ["profile_photo"]
            if self._thumbnails:
                update_fields.extend(["profile_photo_medium", "profile_photo_small"])
            instance.save(update_fields=update_fields)

        return instance


#########################
# BiographyForm Class

# Form for creating or editing a member's rich text biography.
# Supports HTML input and optional image embedding via TinyMCE.

# Meta:
# - model: Biography
# - fields: includes body (HTML content of the biography)


class BiographyForm(forms.ModelForm):
    class Meta:
        model = Biography
        fields = ["content"]


class EmergencyContactForm(forms.ModelForm):
    class Meta:
        model = EmergencyContact
        fields = [
            "name",
            "relationship",
            "home_phone",
            "mobile_phone",
            "preferred_contact_method",
            "preferred_contact_details",
            "address",
        ]
        widgets = {
            "address": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
            "preferred_contact_method": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name not in self.Meta.widgets:
                field.widget.attrs["class"] = "form-control"


class EmergencyContactDeclineForm(forms.Form):
    confirmation = forms.CharField(
        help_text='Type "NO EMERGENCY CONTACT" to confirm.',
    )

    def clean_confirmation(self):
        confirmation = self.cleaned_data["confirmation"].strip().upper()
        if confirmation != "NO EMERGENCY CONTACT":
            raise ValidationError("Enter the confirmation phrase exactly.")
        return confirmation


#########################
# SetPasswordForm Class

# Custom form for allowing a logged-in user to set or update their password.
# Used when transitioning from OAuth to username/password authentication.

# Fields:
# - new_password1: new password
# - new_password2: confirmation of new password

# Methods:
# - clean(): validates that the two passwords match


class SetPasswordForm(forms.Form):
    new_password1 = forms.CharField(label="New password", widget=forms.PasswordInput)
    new_password2 = forms.CharField(
        label="Confirm new password", widget=forms.PasswordInput
    )

    def clean(self):
        # BaseForm.clean() always returns a dict here; the ``or {}`` guards
        # the stubs' Optional return type for custom clean() overrides.
        cleaned_data = super().clean() or {}
        p1 = cleaned_data.get("new_password1")
        p2 = cleaned_data.get("new_password2")
        if p1 and p2 and p1 != p2:
            raise ValidationError("Passwords do not match.")
        return cleaned_data


class DirectRecipientPasswordResetForm(PasswordResetForm):
    """Password reset form with OAuth account support.

    Password reset emails intentionally bypass EMAIL_DEV_MODE redirection so the
    member who requested access always receives the reset link directly.
    """

    def get_users(self, email):
        """Return active users matching email, including OAuth-only accounts.

        Django's default PasswordResetForm excludes users with unusable passwords.
        In this project, many members authenticate via OAuth first and therefore
        start with an unusable local password. They should still be able to use
        "Forgot your password?" to bootstrap a local password.
        """
        if not normalize_email(email):
            return []
        # Include inactive accounts in ambiguity detection: the identity rule
        # applies to every account, even before a tenant finishes migration.
        matches = list(email_matches(get_user_model()._default_manager.all(), email))
        if len(matches) > 1:
            logging.getLogger(__name__).error(
                "Password reset blocked: ambiguous email identity for member IDs %s",
                [user.pk for user in matches],
            )
            return []
        return [user for user in matches if user.is_active]

    # Intentionally diverges from PasswordResetForm.send_mail in two ways:
    # it returns the backend's accepted-message count (Django ignores the
    # value and the stubs declare None, but send_password_reset surfaces it
    # to callers), and it lets send failures propagate instead of Django's
    # swallow-and-log ``except Exception``, so send_password_reset can
    # catch them around form.save() and report per-address failures.
    def send_mail(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        subject_template_name: str,
        email_template_name: str,
        context: dict[str, Any],
        from_email: str | None,
        to_email: str,
        html_email_template_name: str | None = None,
    ) -> int:
        subject = loader.render_to_string(subject_template_name, context)
        subject = "".join(subject.splitlines())
        body = loader.render_to_string(email_template_name, context)
        normalized_from_email = enforce_noreply_from_email(from_email)

        email_message = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=normalized_from_email,
            to=[normalize_email(to_email)],
            apply_dev_mode=False,
        )

        if html_email_template_name is not None:
            html_email = loader.render_to_string(html_email_template_name, context)
            email_message.attach_alternative(html_email, "text/html")

        # The number of messages the backend accepted (1 or 0). Django's
        # PasswordResetForm.save() ignores it; send_password_reset reads it.
        return email_message.send()


class PasswordResetConfirmForm(AuthSetPasswordForm):
    """Save password resets without overwriting concurrent member changes."""

    def save(self, commit=True):
        self.user.set_password(self.cleaned_data["new_password1"])
        if commit:
            self.user.save(update_fields=["password"])
        return self.user


#########################
# SafetyReportForm Class

# Form for submitting safety observations.
# Members can optionally submit anonymously.

# Related: Issue #554 - Add Safety Report form accessible to any member


class SafetyReportForm(forms.ModelForm):
    """Form for members to submit safety observations."""

    class Meta:
        model = SafetyReport
        fields = ["observation", "observation_date", "location", "is_anonymous"]
        widgets = {
            "observation": TinyMCE(
                attrs={
                    "cols": 80,
                    "rows": 10,
                    "placeholder": "Describe what you observed...",
                },
            ),
            "observation_date": forms.DateInput(
                attrs={
                    "type": "date",
                    "class": "form-control",
                },
            ),
            "location": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "e.g., Runway, Launch area, Tie-down area",
                },
            ),
            "is_anonymous": forms.CheckboxInput(
                attrs={
                    "class": "form-check-input",
                },
            ),
        }
        labels = {
            "observation": "What did you observe?",
            "observation_date": "When did this occur? (optional)",
            "location": "Where did this occur? (optional)",
            "is_anonymous": "Submit anonymously",
        }
        help_texts = {
            "observation": "Describe the safety concern in as much detail as possible.",
            "is_anonymous": (
                "If checked, your identity will not be recorded with this report. "
                "Be honest - anonymous reports are taken seriously."
            ),
        }


# SafetyReportOfficerForm Class

# Form for safety officers to update report status, notes, and actions taken.
# Related: Issue #585 - Safety Officer Interface


class SafetyReportOfficerForm(forms.ModelForm):
    """Form for safety officers to update safety reports."""

    class Meta:
        model = SafetyReport
        fields = ["status", "officer_notes", "actions_taken"]
        widgets = {
            "status": forms.Select(
                attrs={
                    "class": "form-select",
                },
            ),
            "officer_notes": TinyMCE(
                attrs={
                    "cols": 80,
                    "rows": 6,
                },
            ),
            "actions_taken": TinyMCE(
                attrs={
                    "cols": 80,
                    "rows": 6,
                },
            ),
        }
        labels = {
            "status": "Report Status",
            "officer_notes": "Internal Notes (not visible to reporter)",
            "actions_taken": "Actions Taken",
        }
        help_texts = {
            "officer_notes": "These notes are only visible to safety officers.",
            "actions_taken": "Describe what actions were taken to address this concern.",
        }
