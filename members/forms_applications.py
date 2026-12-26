"""Forms for the membership application and its review page.

``MembershipApplicationForm`` is the applicant's form. State and postal code
are required for the ``USA`` country choice only, and the emergency contact is
required when ``membership_application_require_emergency_contact`` is set in
``SiteConfiguration``. It rejects a new application for an e-mail address that
already has one pending, under review, awaiting information or waitlisted, and
it stores 0 for flight hours left blank.

``MembershipApplicationReviewForm`` is the form on the review page in
``members.views_applications``, which acts on its ``review_action`` field. The
digits-only rule for the SSA and FAA numbers is applied in ``clean`` rather
than in field cleaners; ``clean`` reads the raw posted values for those two
fields. The same digits-only rule is repeated in
``MembershipApplication.approve_application`` and in the
``audit_application_identifiers`` command.
"""

import re

from django import forms
from django.core.exceptions import ValidationError
from django.db import models

from members.constants.locations import (
    COUNTRY_CHOICES as MEMBERSHIP_APPLICATION_COUNTRY_CHOICES,
)
from siteconfig.models import SiteConfiguration

from .models_applications import MembershipApplication


def _clean_digits_only(value, label):
    """Trim and require digits-only identifiers (issue #1227).

    Accepts blank values. Rejects anything with letters, prefixes,
    punctuation, signs, decimals, exponents or internal spaces — no digit
    extraction. ASCII digits only, so full-width/unicode digits fail.
    """
    text = (value or "").strip()
    if text and not re.fullmatch(r"[0-9]+", text):
        raise forms.ValidationError(
            f"Enter the {label} as digits only (0-9), or leave it blank."
        )
    return text


class MembershipApplicationForm(forms.ModelForm):
    """
    Form for membership applications from non-logged-in users.
    Based on the legacy PDF membership application form.
    """

    # Custom widget choices for better UX
    GLIDER_RATING_WIDGET_CHOICES = [
        ("none", "None / Not a pilot"),
        ("student", "Student pilot"),
        ("sport", "Sport pilot"),
        ("transition", "Transition training"),
        ("private", "Private pilot - Glider"),
        ("commercial", "Commercial pilot - Glider"),
        ("foreign", "Foreign pilot"),
    ]

    COUNTRY_CHOICES = MEMBERSHIP_APPLICATION_COUNTRY_CHOICES

    # Override country field as ChoiceField to ensure proper dropdown rendering
    country = forms.ChoiceField(
        choices=COUNTRY_CHOICES,
        initial="USA",
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    class Meta:
        model = MembershipApplication
        fields = [
            # Personal Information
            "first_name",
            "middle_initial",
            "last_name",
            "name_suffix",
            "email",
            "phone",
            "mobile_phone",
            "address_line1",
            "address_line2",
            "city",
            "state",
            "zip_code",
            "country",
            # Emergency Contact
            "emergency_contact_name",
            "emergency_contact_relationship",
            "emergency_contact_phone",
            # Aviation Experience
            "pilot_certificate_number",
            "glider_rating",
            "has_private_pilot",
            "has_commercial_pilot",
            "has_cfi",
            "total_flight_hours",
            "glider_flight_hours",
            "recent_flight_hours",
            "ssa_member_number",
            # History
            "previous_club_memberships",
            "previous_member_at_this_club",
            "previous_membership_details",
            "insurance_rejection_history",
            "insurance_rejection_details",
            "club_rejection_history",
            "club_rejection_details",
            "aviation_incidents",
            "aviation_incident_details",
            # Goals and Interests
            "soaring_goals",
            "availability",
            # Agreement
            "agrees_to_terms",
            "agrees_to_safety_rules",
            "agrees_to_financial_obligations",
            # Additional
            "additional_comments",
        ]

        widgets = {
            # Personal Information
            "first_name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "First Name",
                    "required": True,
                }
            ),
            "middle_initial": forms.TextInput(
                attrs={"class": "form-control", "placeholder": "M", "maxlength": 2}
            ),
            "last_name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Last Name",
                    "required": True,
                }
            ),
            "name_suffix": forms.Select(attrs={"class": "form-select"}),
            "email": forms.EmailInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "your.email@example.com",
                    "required": True,
                }
            ),
            "phone": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "(555) 123-4567",
                    "required": True,
                }
            ),
            "mobile_phone": forms.TextInput(
                attrs={"class": "form-control", "placeholder": "(555) 123-4567"}
            ),
            # Address
            "address_line1": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Street Address (e.g., 123 Main St or 1-2-3 Ginza)",
                    "required": True,
                }
            ),
            "address_line2": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Apartment, Suite, Ward, District, etc.",
                }
            ),
            "city": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "City, Town, or Prefecture",
                    "required": True,
                }
            ),
            "state": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "State/Province (required for US addresses)",
                }
            ),
            "zip_code": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "ZIP/Postal Code (required for US addresses)",
                }
            ),
            "country": forms.Select(attrs={"class": "form-select"}),
            # Emergency Contact
            "emergency_contact_name": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Full Name",
                }
            ),
            "emergency_contact_relationship": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "e.g., Spouse, Parent, Sibling, Friend",
                }
            ),
            "emergency_contact_phone": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "(555) 867-5309",
                }
            ),
            # Aviation Experience
            # Digits-only identifier (issue #1227): hint the numeric keypad
            # but stay a TextInput so leading zeros survive (identifiers, not
            # integers). Server-side validation is authoritative.
            "pilot_certificate_number": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "FAA Certificate Number (US pilots only)",
                    "inputmode": "numeric",
                    "pattern": "[0-9]*",
                }
            ),
            "glider_rating": forms.Select(attrs={"class": "form-select"}),
            "total_flight_hours": forms.NumberInput(
                attrs={"class": "form-control", "min": 0, "placeholder": "0"}
            ),
            "glider_flight_hours": forms.NumberInput(
                attrs={"class": "form-control", "min": 0, "placeholder": "0"}
            ),
            "recent_flight_hours": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "min": 0,
                    "placeholder": "Hours in last 24 months",
                }
            ),
            "ssa_member_number": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "SSA Member Number (if applicable)",
                    "inputmode": "numeric",
                    "pattern": "[0-9]*",
                }
            ),
            # History - Text areas
            "previous_club_memberships": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "List any previous soaring club memberships, including club names and years of membership",
                }
            ),
            "previous_membership_details": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Please provide details about your previous membership at this club (years active, reason for leaving, etc.)",
                }
            ),
            "insurance_rejection_details": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Please explain the circumstances of any insurance rejection",
                }
            ),
            "club_rejection_details": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Please explain the circumstances of any club membership rejection",
                }
            ),
            "aviation_incident_details": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Please provide details of any aviation incidents or accidents",
                }
            ),
            # Goals and Interests
            "soaring_goals": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 4,
                    "placeholder": "What are your goals with soaring? What interests you about our club?",
                    "required": True,
                }
            ),
            "availability": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "When are you typically available? (e.g., weekends, specific days, seasons)",
                }
            ),
            # Additional Comments
            "additional_comments": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Any additional information you'd like to share with us",
                }
            ),
        }

        labels = {
            "first_name": "First Name",
            "middle_initial": "Middle Initial",
            "last_name": "Last Name",
            "name_suffix": "Suffix",
            "email": "Email Address",
            "phone": "Phone",
            "mobile_phone": "Mobile Phone",
            "address_line1": "Street Address",
            "address_line2": "Address Line 2",
            "city": "City",
            "state": "State/Province",
            "zip_code": "ZIP/Postal Code",
            "country": "Country",
            "emergency_contact_name": "Emergency Contact Name",
            "emergency_contact_relationship": "Relationship",
            "emergency_contact_phone": "Emergency Contact Phone",
            "pilot_certificate_number": "FAA Pilot Certificate Number",
            "glider_rating": "Current Glider Rating",
            "has_private_pilot": "Private Pilot Certificate",
            "has_commercial_pilot": "Commercial Pilot Certificate",
            "has_cfi": "Certified Flight Instructor - Glider (CFI-G)",
            "total_flight_hours": "Total Flight Hours (All Aircraft)",
            "glider_flight_hours": "Glider Flight Hours",
            "recent_flight_hours": "Recent Flight Hours (Last 24 Months)",
            "ssa_member_number": "SSA Member Number",
            "previous_club_memberships": "Previous Club Memberships",
            "previous_member_at_this_club": "Have you ever been a member of this club before?",
            "previous_membership_details": "Previous Membership Details",
            "insurance_rejection_history": "Have you ever been rejected for aviation insurance?",
            "insurance_rejection_details": "Insurance Rejection Details",
            "club_rejection_history": "Have you ever been rejected for club membership?",
            "club_rejection_details": "Club Rejection Details",
            "aviation_incidents": "Have you been involved in aviation incidents/accidents?",
            "aviation_incident_details": "Aviation Incident Details",
            "soaring_goals": "Your Soaring Goals and Interest in Our Club",
            "availability": "Availability for Club Activities",
            "agrees_to_terms": "I agree to abide by all club rules and regulations",
            "agrees_to_safety_rules": "I agree to follow all club safety procedures",
            "agrees_to_financial_obligations": "I agree to meet all financial obligations as a club member",
            "additional_comments": "Additional Comments",
        }

        # Issue #1174: explain the contact-number precedence to applicants.
        help_texts = {
            "mobile_phone": "Preferred number for contact when provided.",
            "phone": "Fallback number used when no mobile phone is provided.",
            # Issue #1227: digits-only identifiers; don't guess.
            "ssa_member_number": (
                "Digits only. Leave blank if you don't know your number."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Override glider rating choices for better display
        self.fields["glider_rating"].choices = self.GLIDER_RATING_WIDGET_CHOICES

        # Make agreement fields required
        self.fields["agrees_to_terms"].required = True
        self.fields["agrees_to_safety_rules"].required = True
        self.fields["agrees_to_financial_obligations"].required = True

        # Make soaring goals required
        self.fields["soaring_goals"].required = True

        # State and postal code are required for US addresses only. The model
        # fields are non-blank for legacy US applications, so override their
        # generated form requirements when a submitted non-US country is used.
        country = (
            self.data.get(self.add_prefix("country"))
            if self.is_bound
            else self.initial.get("country")
        ) or self.fields["country"].initial
        if country != "USA":
            self.fields["state"].required = False
            self.fields["zip_code"].required = False

        # Require a complete emergency contact if the club turned that on.
        # Otherwise the model still rejects a partly filled-in contact.
        config = SiteConfiguration.objects.first()
        if config and config.membership_application_require_emergency_contact:
            self.fields["emergency_contact_name"].required = True
            self.fields["emergency_contact_relationship"].required = True
            self.fields["emergency_contact_phone"].required = True

        # Make aviation experience fields optional for beginners
        self.fields["glider_rating"].required = False
        self.fields["total_flight_hours"].required = False
        self.fields["glider_flight_hours"].required = False
        self.fields["recent_flight_hours"].required = False
        self.fields["pilot_certificate_number"].required = False

    def clean_pilot_certificate_number(self):
        return _clean_digits_only(
            self.cleaned_data.get("pilot_certificate_number"),
            "FAA pilot certificate number",
        )

    def clean_ssa_member_number(self):
        return _clean_digits_only(
            self.cleaned_data.get("ssa_member_number"), "SSA member number"
        )

    def clean_email(self):
        """Reject duplicate pending applications.

        Existing account emails are deliberately NOT rejected here: the
        applicant may be an existing member re-applying (or re-registering),
        and the SSA-conflict reuse path on the review side handles linking
        the new application to the existing member.
        """
        from members.email_identity import normalize_email

        email = normalize_email(self.cleaned_data.get("email"))
        if email:
            # Check if there's already a pending application with this email
            existing_app = MembershipApplication.objects.filter(
                email__iexact=email,
                status__in=[
                    "pending",
                    "under_review",
                    "additional_info_needed",
                    "waitlisted",
                ],
            ).first()
            if existing_app:
                raise ValidationError(
                    f"There is already a pending membership application for this email address "
                    f"(submitted on {existing_app.submitted_at.strftime('%B %d, %Y')}). "
                    f"Please contact our membership managers if you have questions."
                )

        return email

    def clean(self):
        """Validate form data and handle conditional requirements."""
        super().clean()
        cleaned_data = self.cleaned_data

        # Validate agreement checkboxes
        if not cleaned_data.get("agrees_to_terms"):
            self.add_error(
                "agrees_to_terms", "You must agree to the club terms and conditions."
            )
        if not cleaned_data.get("agrees_to_safety_rules"):
            self.add_error(
                "agrees_to_safety_rules", "You must agree to follow club safety rules."
            )
        if not cleaned_data.get("agrees_to_financial_obligations"):
            self.add_error(
                "agrees_to_financial_obligations",
                "You must agree to meet financial obligations.",
            )

        # If insurance rejection is checked, details are required
        if cleaned_data.get("insurance_rejection_history") and not cleaned_data.get(
            "insurance_rejection_details"
        ):
            self.add_error(
                "insurance_rejection_details",
                "Please explain the insurance rejection circumstances.",
            )

        # If club rejection is checked, details are required
        if cleaned_data.get("club_rejection_history") and not cleaned_data.get(
            "club_rejection_details"
        ):
            self.add_error(
                "club_rejection_details",
                "Please explain the club rejection circumstances.",
            )

        # If aviation incidents is checked, details are required
        if cleaned_data.get("aviation_incidents") and not cleaned_data.get(
            "aviation_incident_details"
        ):
            self.add_error(
                "aviation_incident_details",
                "Please provide details about the aviation incidents.",
            )

        # Validate address fields based on country
        country = cleaned_data.get("country") or "USA"
        if country == "USA":
            # For US addresses, state and zip are required
            if not cleaned_data.get("state"):
                self.add_error("state", "State is required for US addresses.")
            if not cleaned_data.get("zip_code"):
                self.add_error("zip_code", "ZIP code is required for US addresses.")
        else:
            # For non-US addresses, state and zip are optional
            # Update field labels to be more generic
            pass

        # If they have pilot certificates, validate certificate number (except foreign pilots)
        glider_rating = cleaned_data.get("glider_rating") or "none"
        if not cleaned_data.get("glider_rating"):
            cleaned_data["glider_rating"] = "none"
        has_any_rating = any(
            [
                cleaned_data.get("has_private_pilot"),
                cleaned_data.get("has_commercial_pilot"),
                cleaned_data.get("has_cfi"),
                glider_rating not in ["none", ""],
            ]
        )
        is_foreign_pilot = glider_rating == "foreign"

        # Only require FAA certificate number for US pilots with ratings.
        # Skipped when the value failed digits-only validation (#1227) so an
        # invalid entry produces one error, not a spurious "required" as well.
        if (
            has_any_rating
            and not is_foreign_pilot
            and not cleaned_data.get("pilot_certificate_number")
            and "pilot_certificate_number" not in self.errors
        ):
            self.add_error(
                "pilot_certificate_number",
                "Please provide your FAA pilot certificate number since you indicated you have US pilot ratings.",
            )

        # Validate flight hours make sense (provide defaults for missing values)
        total_hours = cleaned_data.get("total_flight_hours")
        glider_hours = cleaned_data.get("glider_flight_hours")
        recent_hours = cleaned_data.get("recent_flight_hours")

        # Set defaults if not provided
        if total_hours is None:
            cleaned_data["total_flight_hours"] = 0
            total_hours = 0
        if glider_hours is None:
            cleaned_data["glider_flight_hours"] = 0
            glider_hours = 0
        if recent_hours is None:
            cleaned_data["recent_flight_hours"] = 0
            recent_hours = 0

        # Ensure country has a default value
        if not cleaned_data.get("country"):
            cleaned_data["country"] = "USA"

        # Only validate relationships if values are provided
        if glider_hours > total_hours:
            self.add_error(
                "glider_flight_hours", "Glider hours cannot exceed total flight hours."
            )

        if recent_hours > total_hours:
            self.add_error(
                "recent_flight_hours", "Recent hours cannot exceed total flight hours."
            )

        return cleaned_data


class MembershipApplicationReviewForm(forms.ModelForm):
    """
    Form for membership managers to review and make decisions on applications.
    """

    REVIEW_ACTIONS = [
        ("", "--- Select Action ---"),
        ("approve", "Approve Application"),
        ("approve_existing_member", "Approve as Existing Member"),
        ("save_corrections", "Save Corrections"),
        ("waitlist", "Add to Waiting List"),
        ("need_info", "Request Additional Information"),
        ("reject", "Reject Application"),
        ("save_notes", "Save Notes Only"),
    ]

    review_action = forms.ChoiceField(
        choices=REVIEW_ACTIONS,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    confirm_same_person = forms.BooleanField(
        required=False,
        label="I have verified this is the same person",
        help_text=(
            "Required to approve as an existing member. Confirm the existing "
            "member record shown above belongs to the applicant before approving."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    class Meta:
        model = MembershipApplication
        fields = [
            "status",
            "admin_notes",
            "waitlist_position",
            "ssa_member_number",
            # Issue #1227: the FAA number is editable here so a reviewer can
            # correct a legacy invalid value. Validation is action-scoped in
            # clean() — a field-level cleaner would block administrative
            # actions (save_notes, need_info, reject, waitlist) whose purpose
            # is often to ask the applicant for the correct number.
            "pilot_certificate_number",
        ]
        widgets = {
            "status": forms.Select(attrs={"class": "form-select"}),
            "admin_notes": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 4,
                    "placeholder": "Private notes for membership managers (not visible to applicant)",
                }
            ),
            "waitlist_position": forms.NumberInput(
                attrs={"class": "form-control", "min": 1}
            ),
            # TextInput with a numeric hint, not NumberInput: leading zeros
            # must survive (identifiers, not integers) — issue #1227.
            "ssa_member_number": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "maxlength": 20,
                    "inputmode": "numeric",
                    "pattern": "[0-9]*",
                }
            ),
            "pilot_certificate_number": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "maxlength": 32,
                    "inputmode": "numeric",
                    "pattern": "[0-9]*",
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Status is handled by review_action, not directly by the form
        self.fields["status"].required = False
        self.fields["status"].widget = forms.HiddenInput()

        # SSA number is optional on the model; keep it editable so a
        # coordinator can correct a wrong number (#1061).
        self.fields["ssa_member_number"].required = False

        # FAA number is optional on the model too, editable for corrections
        # (#1227). The conditional requirement (any US rating, not a foreign
        # pilot) is enforced in clean(), not here, so administrative actions
        # on legacy rows are not blocked by it.
        self.fields["pilot_certificate_number"].required = False

        # If on waitlist, show position field
        if self.instance and self.instance.status == "waitlisted":
            self.fields["waitlist_position"].widget.attrs["readonly"] = False
        else:
            self.fields["waitlist_position"].widget = forms.HiddenInput()

    # Actions that must carry valid posted identifiers (issue #1227). An
    # invalid stored value re-renders with a field error and stops until it
    # is corrected; nothing is silently rewritten.
    IDENTIFIER_CORRECTION_ACTIONS = frozenset(
        {"approve", "approve_existing_member", "save_corrections"}
    )

    def _clean_review_identifier(self, field, label, review_action, instance):
        """Action-scoped digits-only validation for one identifier field.

        Rules (issue #1227):
        - field absent from POST (older cached form): skip — the view's
          not-in-POST guard restores the stored value.
        - unchanged invalid stored identifier on an administrative action
          (save_notes, need_info, reject, waitlist): passes, so one legacy
          value cannot block actions whose purpose is often to ask the
          applicant for the correct number.
        - any attempted correction (posted != stored, any action): must be
          digits-only.
        - approve / approve_existing_member / save_corrections: the posted
          value must be valid; an invalid stored value re-renders with an
          error until corrected.
        """
        if field not in self.data:
            return
        stored = (getattr(instance, field, None) or "").strip()
        posted = (self.data.get(field) or "").strip()
        changed = posted != stored
        invalid = bool(posted) and not re.fullmatch(r"[0-9]+", posted)
        if invalid and (review_action in self.IDENTIFIER_CORRECTION_ACTIONS or changed):
            self.add_error(
                field,
                f"Enter the {label} as digits only (0-9), or leave it blank.",
            )

    def clean(self):
        """Validate review form data."""
        super().clean()
        cleaned_data = self.cleaned_data
        review_action = cleaned_data.get("review_action")
        admin_notes = cleaned_data.get("admin_notes", "").strip()

        # If requesting more info, require admin notes explaining what's needed
        if review_action == "need_info" and not admin_notes:
            raise ValidationError(
                {
                    "admin_notes": "Please explain what additional information is needed from the applicant."
                }
            )

        instance = self.instance
        self._clean_review_identifier(
            "ssa_member_number", "SSA member number", review_action, instance
        )
        self._clean_review_identifier(
            "pilot_certificate_number",
            "FAA pilot certificate number",
            review_action,
            instance,
        )

        # Conditional FAA requirement on the review side (#1227): the
        # application form requires the FAA number when the applicant holds
        # any US rating and is not a foreign pilot; a reviewer must not clear
        # it to bypass that. Enforced for correction/approval actions and for
        # any attempted clearing, so administrative actions on legacy rows
        # with a blank number are not blocked.
        glider_rating = (instance.glider_rating or "none").strip()
        has_any_rating = any(
            [
                instance.has_private_pilot,
                instance.has_commercial_pilot,
                instance.has_cfi,
                glider_rating not in ("none", ""),
            ]
        )
        faa_required = has_any_rating and glider_rating != "foreign"
        faa_posted_present = "pilot_certificate_number" in self.data
        faa_posted = (
            (self.data.get("pilot_certificate_number") or "").strip()
            if faa_posted_present
            else None
        )
        stored_faa = (instance.pilot_certificate_number or "").strip()
        if (
            faa_required
            and faa_posted_present
            and not faa_posted
            and (review_action in self.IDENTIFIER_CORRECTION_ACTIONS or stored_faa)
        ):
            self.add_error(
                "pilot_certificate_number",
                "Please provide the FAA pilot certificate number since the applicant indicated US pilot ratings.",
            )

        # If adding to waitlist, position is required
        if review_action == "waitlist" and not cleaned_data.get("waitlist_position"):
            # Auto-assign next position if not provided
            from .models_applications import MembershipApplication

            max_position = MembershipApplication.objects.filter(
                status="waitlisted"
            ).aggregate(max_pos=models.Max("waitlist_position"))["max_pos"]
            cleaned_data["waitlist_position"] = (max_position or 0) + 1

        return cleaned_data
