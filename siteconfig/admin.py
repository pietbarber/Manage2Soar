"""Django admin registrations for the ``siteconfig`` models.

Things to know before changing it:

- ``SiteConfigurationAdmin`` allows adding a row only while none exists
  and does not allow deleting it.
- ``SiteConfigurationAdminForm`` excludes ``turnstile_secret_encrypted``.
  The secret is entered through a write-only field and encrypted with
  ``siteconfig.turnstile_crypto`` during form cleaning; leaving the field
  blank keeps the stored value, and a separate checkbox clears it. The
  form also presents ``member_profile_field_policies`` as one checkbox per
  field and writes each back as ``"direct"`` or ``"disabled"``.
- ``MailingListAdminForm`` replaces the ``criteria`` JSON field with a
  multiple-choice field and copies the selection onto the instance in
  ``_post_clean``, before model validation runs.
- ``MembershipStatusRoleMappingAdmin`` wraps saves and deletes in
  ``siteconfig.audit.actor_scope`` so the audit events written by the
  model's signal receivers record who made the change. The audit events
  themselves are registered read-only.
- ``MembershipStatusAdmin`` checks for members using a status before
  deleting it, for both single and bulk deletes.
"""

from zoneinfo import available_timezones

from django import forms
from django.contrib import admin, messages
from django.utils.html import format_html

from duty_roster.models import DutyRoleDefinition
from members.authorization import has_admin_model_permission
from members.role_definitions import CANONICAL_ROLES, mailing_list_role_label
from members.role_preview import has_preview_group
from utils.admin_helpers import AdminHelperMixin

from .models import (
    MEMBER_PROFILE_POLICY_FIELDS,
    ChargeableItem,
    EmailAlias,
    MailingList,
    MailingListCriterion,
    MembershipBillingRule,
    MembershipGliderRentalRule,
    MembershipStatus,
    MembershipStatusRoleMapping,
    MembershipStatusRoleMappingEvent,
    SiteConfiguration,
)
from .turnstile_crypto import TurnstileCredentialError, encrypt_turnstile_secret


class MailingListAdminForm(forms.ModelForm):
    """Custom form with multi-select widget for criteria."""

    criteria_select = forms.MultipleChoiceField(
        choices=(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Membership Criteria",
        help_text="Select criteria for list membership. Members matching ANY selected criterion will be included.",
    )

    class Meta:
        model = MailingList
        fields = [
            "name",
            "description",
            "is_active",
            "sort_order",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from members.models import MemberTag, RoleMetadata

        selected = list(self.instance.criteria or []) if self.instance else []
        eligible_roles = list(RoleMetadata.objects.filter(mailing_list_eligible=True))
        eligible_role_keys = {metadata.key for metadata in eligible_roles}
        # Built-in roles historically also had boolean Member criteria. Once
        # the canonical group-backed role is available, showing both gives
        # admins two labels for the same audience. Keep the legacy criterion
        # valid for existing lists, but expose the canonical selector for new
        # configuration.
        hidden_legacy_criteria = {
            role.legacy_flag
            for role in CANONICAL_ROLES
            if role.key in eligible_role_keys and role.legacy_flag
        }
        criterion_choices = [
            choice
            for choice in MailingListCriterion.choices
            if choice[0] not in hidden_legacy_criteria
        ]
        role_choices = [
            (f"role:{role.key}", mailing_list_role_label(role))
            for role in eligible_roles
        ]
        tag_choices = [
            (f"tag:{tag.key}", tag.display_label)
            for tag in MemberTag.objects.filter(is_active=True)
        ]
        known_values = {value for value, _label in criterion_choices}
        known_values.update(value for value, _label in role_choices)
        known_values.update(value for value, _label in tag_choices)
        # Keep legacy/stale values selectable while editing an existing list;
        # model validation still prevents newly accepting an ineligible role.
        selected_roles = {
            role_key: criterion
            for criterion in selected
            if (role_key := MailingList._role_key_from_selector(criterion))
        }
        role_metadata = {
            role.key: role
            for role in RoleMetadata.objects.filter(key__in=selected_roles)
        }
        selected_tag_keys = {
            tag_key: criterion
            for criterion in selected
            if (tag_key := MailingList._tag_key_from_selector(criterion))
        }
        tags = {
            tag.key: tag for tag in MemberTag.objects.filter(key__in=selected_tag_keys)
        }
        preserved = []
        for value in selected:
            if value in known_values:
                continue
            role_key = MailingList._role_key_from_selector(value)
            role = role_metadata.get(role_key)
            if role_key:
                if role is None:
                    label = f"⚠️ {value} (stale/missing role metadata)"
                else:
                    label = MailingList._role_display(role_key, role)
            elif tag_key := MailingList._tag_key_from_selector(value):
                tag = tags.get(tag_key)
                if tag is None:
                    label = f"⚠️ {value} (stale/missing tag)"
                else:
                    label = MailingList._tag_display(tag_key, tag)
            else:
                # A bare hidden legacy criterion (e.g. "webmaster") is still a
                # valid MailingListCriterion code — render it with its original
                # label so an existing list stays editable without a "stale"
                # warning. Only truly unknown values get the stale label.
                criterion_label = dict(MailingListCriterion.choices).get(value)
                if criterion_label is not None:
                    label = criterion_label
                else:
                    label = f"⚠️ {value} (stale criterion)"
            preserved.append((value, label))

        self.fields["criteria_select"].choices = [
            *criterion_choices,
            *role_choices,
            *tag_choices,
            *preserved,
        ]
        # Pre-populate criteria_select from the JSON field
        if self.instance and self.instance.pk:
            self.fields["criteria_select"].initial = self.instance.criteria or []

    def _post_clean(self):
        """Copy criteria_select to instance.criteria before model validation."""
        # Copy criteria BEFORE super()._post_clean() runs full_clean()
        if hasattr(self, "cleaned_data"):
            self.instance.criteria = self.cleaned_data.get("criteria_select", [])
        super()._post_clean()

    def save(self, commit=True):
        instance = super().save(commit=False)
        # Criteria already copied in _post_clean, but ensure it's set
        if hasattr(self, "cleaned_data"):
            instance.criteria = self.cleaned_data.get("criteria_select", [])
        if commit:
            instance.save()
        return instance


class SiteConfigurationAdminForm(forms.ModelForm):
    """Admin form with period-neutral reservation cap wording."""

    profile_policy_email = forms.BooleanField(required=False)
    profile_policy_emergency_contacts = forms.BooleanField(required=False)
    profile_policy_profile_photo = forms.BooleanField(required=False)
    profile_policy_biography = forms.BooleanField(required=False)
    profile_policy_password = forms.BooleanField(required=False)
    profile_policy_contact_visibility = forms.BooleanField(required=False)

    # Write-only credential inputs.  The encrypted model field is excluded
    # below, and these fields never receive the stored ciphertext as initial
    # data.  Blank replacement preserves the existing credential; the clear
    # checkbox is an explicit destructive action.
    turnstile_secret = forms.CharField(
        required=False,
        label="Turnstile secret key",
        widget=forms.PasswordInput(
            render_value=False, attrs={"autocomplete": "new-password"}
        ),
        help_text=(
            "Enter a new or replacement secret. Leave blank to keep the current "
            "secret. The value is encrypted before storage and is never displayed."
        ),
    )
    turnstile_secret_clear = forms.BooleanField(
        required=False,
        label="Clear the stored Turnstile secret",
        help_text="Remove the stored secret. This blocks enabled Turnstile submissions.",
    )

    class Meta:
        model = SiteConfiguration
        fields = "__all__"
        exclude = ("member_profile_field_policies", "turnstile_secret_encrypted")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Never populate either credential input from the model instance.
        self.fields["turnstile_secret"].initial = ""
        self.fields["turnstile_secret_clear"].initial = False
        self.initial["turnstile_secret"] = ""
        self.initial["turnstile_secret_clear"] = False
        policies = self.instance.member_profile_field_policies or {}
        for field in MEMBER_PROFILE_POLICY_FIELDS:
            policy_field = self.fields[f"profile_policy_{field}"]
            policy_field.label = field.replace("_", " ").title()
            policy_field.help_text = "Allow members to edit this field directly."
            policy_field.initial = policies.get(field) == "direct"
        reservation_cap_field = self.fields.get("max_reservations_per_year")
        if reservation_cap_field:
            reservation_cap_field.label = "Max reservations per selected period"
            reservation_cap_field.help_text = (
                "Maximum number of glider reservations a member can make in the "
                "selected reservation limit period (yearly or quarterly). Set to 0 "
                "for unlimited."
            )

        timezone_field = self.fields.get("club_timezone")
        if timezone_field:
            tz_set = available_timezones()
            tz_choices = [(tz, tz) for tz in sorted(tz_set)]
            current_tz = (
                self.initial.get("club_timezone")
                or getattr(self.instance, "club_timezone", None)
                or "UTC"
            )
            if current_tz and current_tz not in tz_set:
                tz_choices.insert(0, (current_tz, current_tz))

            self.fields["club_timezone"] = forms.ChoiceField(
                choices=tz_choices,
                required=True,
                initial=current_tz,
                label="Club timezone",
                help_text=(
                    "IANA timezone used for club-local operational dates and scheduling. "
                    "Reference: https://www.iana.org/time-zones"
                ),
            )

        from siteconfig.models import MembershipStatus

        status_choices = MembershipStatus.get_all_status_choices()
        for status_field_name in ("visiting_pilot_status", "new_member_status"):
            status_field = self.fields.get(status_field_name)
            if not status_field:
                continue
            current_status = (
                self.initial.get(status_field_name)
                or getattr(self.instance, status_field_name, None)
                or ""
            )
            if status_field_name == "new_member_status":
                # Only ACTIVE statuses may serve as the approved new-member
                # status: Member.save() deactivates accounts whose status is
                # not active, so an inactive pick would silently create
                # disabled members (#1061 review). Blank does NOT mean a
                # club default: application approvals fail closed when the
                # setting is blank and never guess a status from display
                # order (see
                # members.models_applications.resolve_new_member_status()).
                field_choices = [
                    ("", "— not set (application approvals fail closed) —")
                ] + MembershipStatus.get_active_status_choices()
            else:
                field_choices = status_choices
            if current_status and current_status not in dict(field_choices):
                field_choices = [(current_status, current_status)] + list(field_choices)

            self.fields[status_field_name] = forms.ChoiceField(
                choices=field_choices,
                required=status_field_name != "new_member_status",
                initial=current_status,
                label=status_field.label,
                help_text=status_field.help_text,
            )

    def clean(self):
        # ``or {}`` narrows the stub-typed Optional result, matching the
        # pattern used in logsheet/forms.py.
        cleaned_data = super().clean() or {}
        replacement = cleaned_data.get("turnstile_secret", "")
        clear = cleaned_data.get("turnstile_secret_clear", False)

        if replacement and clear:
            self.add_error(
                "turnstile_secret",
                "Choose either a replacement secret or clearing the stored secret, not both.",
            )
            cleaned_data.pop("turnstile_secret", None)
            cleaned_data.pop("turnstile_secret_clear", None)
            return cleaned_data

        if replacement:
            try:
                cleaned_data["turnstile_secret_encrypted"] = encrypt_turnstile_secret(
                    replacement
                )
            except TurnstileCredentialError:
                self.add_error(
                    "turnstile_secret",
                    "The secret could not be encrypted. Check the deployment encryption-key configuration.",
                )
            # Keep plaintext out of cleaned_data and any later form/audit use.
            cleaned_data.pop("turnstile_secret", None)
        elif clear:
            cleaned_data["turnstile_secret_encrypted"] = ""
            cleaned_data.pop("turnstile_secret", None)
        else:
            # Blank means preserve the existing ciphertext.
            cleaned_data.pop("turnstile_secret", None)
        return cleaned_data

    def _post_clean(self):
        if hasattr(self, "cleaned_data"):
            if "turnstile_secret_encrypted" in self.cleaned_data:
                self.instance.turnstile_secret_encrypted = self.cleaned_data[
                    "turnstile_secret_encrypted"
                ]
            self.instance.member_profile_field_policies = {
                **self.instance.member_profile_field_policies,
                **{
                    field: (
                        "direct"
                        if self.cleaned_data.get(f"profile_policy_{field}")
                        else "disabled"
                    )
                    for field in MEMBER_PROFILE_POLICY_FIELDS
                },
            }
        super()._post_clean()


class DutyRoleDefinitionInline(admin.TabularInline):
    model = DutyRoleDefinition
    extra = 0
    fields = (
        "display_name",
        "key",
        "legacy_role_key",
        "shift_code",
        "is_active",
        "sort_order",
    )
    show_change_link = True
    verbose_name = "Dynamic Duty Role"
    verbose_name_plural = "Dynamic Duty Roles (Prototype)"


@admin.register(SiteConfiguration)
class SiteConfigurationAdmin(AdminHelperMixin, admin.ModelAdmin):
    form = SiteConfigurationAdminForm
    inlines = [DutyRoleDefinitionInline]
    search_fields = ("club_name", "domain_name", "club_abbreviation")

    def has_module_permission(self, request):
        return has_admin_model_permission(
            request.user, "siteconfig", "siteconfiguration", "view"
        )

    def has_view_permission(self, request, obj=None):
        return has_admin_model_permission(
            request.user, "siteconfig", "siteconfiguration", "view"
        )

    def has_add_permission(self, request):
        # Only allow adding if no config exists
        return not SiteConfiguration.objects.exists() and has_admin_model_permission(
            request.user, "siteconfig", "siteconfiguration", "add"
        )

    def has_delete_permission(self, request, obj=None):
        # Prevent deletion
        return False

    def has_change_permission(self, request, obj=None):
        # Model permission is authoritative, with the legacy webmaster grant
        # retained during the transition.
        return has_admin_model_permission(
            request.user, "siteconfig", "siteconfiguration", "change"
        )

    @admin.display(description="Turnstile site key")
    def turnstile_site_key_status(self, obj):
        return "Configured" if obj.turnstile_site_key_configured else "Not configured"

    @admin.display(description="Turnstile secret key")
    def turnstile_secret_status(self, obj):
        # Presence only -- the secret's value is never displayed, logged, or
        # exported anywhere.
        return "Configured" if obj.turnstile_secret_configured else "Not configured"

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # Warn about a half-configured Turnstile setup before the form
        # renders: enabled with a missing key means contact form submissions
        # are being blocked (fail closed, issue #1099). The check is gated on
        # this model's permissions: get_object() does not filter by
        # permission, and MessageMiddleware persists staged messages even on
        # the 403 response super() returns for unauthorized callers.
        if object_id and self.has_view_or_change_permission(request):
            obj = self.get_object(request, object_id)
            if obj is not None and obj.turnstile_contact_enabled:
                missing = []
                if not obj.turnstile_site_key_configured:
                    missing.append("site key")
                if not obj.turnstile_secret_configured:
                    missing.append("secret key")
                if missing:
                    self.message_user(
                        request,
                        "Contact form Turnstile is enabled but missing: "
                        + " and ".join(missing)
                        + ". Contact form submissions are being blocked until "
                        "the configuration is complete. These indicators show "
                        "whether credentials are present, not that they are "
                        "verified working.",
                        messages.WARNING,
                    )
        return super().changeform_view(request, object_id, form_url, extra_context)

    readonly_fields = (
        "visiting_pilot_token",
        "visiting_pilot_token_created",
        # Set only by the setup wizard, which keeps it in step with the
        # opening entry. Editing it here would skip those checks.
        "club_accounting_start_date",
        "turnstile_site_key_status",
        "turnstile_secret_status",
    )
    actions = ["regenerate_visiting_pilot_token"]
    fieldsets = (
        (
            "Basic Information",
            {
                "fields": (
                    "club_name",
                    "domain_name",
                    "canonical_url",
                    "club_timezone",
                    "club_abbreviation",
                    "club_logo",
                    "club_nickname",
                )
            },
        ),
        (
            "Contact Information",
            {
                "fields": (
                    "contact_welcome_text",
                    "contact_response_info",
                    "contact_spam_keywords",
                    # Optional Cloudflare Turnstile protection (issue #1099)
                    "turnstile_contact_enabled",
                    "turnstile_site_key",
                    "turnstile_allowed_hostnames",
                    "turnstile_site_key_status",
                    "turnstile_secret_status",
                    "turnstile_secret",
                    "turnstile_secret_clear",
                    "club_address_line1",
                    "club_address_line2",
                    "club_city",
                    "club_state",
                    "club_zip_code",
                    "club_country",
                    "club_phone",
                    "operations_info",
                ),
                "description": (
                    "Contact form and location information for visitors. "
                    "Turnstile indicators show whether credentials are "
                    "present, not that they are verified working."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Member Profile Self-Service",
            {
                "fields": ("member_profile_self_service_enabled",)
                + tuple(
                    f"profile_policy_{field_name}"
                    for field_name in MEMBER_PROFILE_POLICY_FIELDS
                ),
                "description": (
                    "Configure which profile fields members may edit directly. "
                    "Collapsed by default to keep the site settings page compact."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Member Contact Visibility Defaults",
            {
                "fields": (
                    "share_member_email_by_default",
                    "share_member_phone_by_default",
                    "share_member_address_by_default",
                ),
                "description": (
                    "Default visibility for member contact details when a member "
                    "has not set an individual preference."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Member Display Preferences",
            {
                "fields": ("member_name_ordering", "show_today_roster_group"),
                "description": "Configure member and pilot dropdown display.",
                "classes": ("collapse",),
            },
        ),
        (
            "Scheduling Options",
            {
                "fields": (
                    "schedule_instructors",
                    "schedule_tow_pilots",
                    "schedule_duty_officers",
                    "schedule_assistant_duty_officers",
                    "schedule_commercial_pilots",
                    "commercial_rides_enabled",
                    "duty_default_max_assignments_per_month",
                    "use_ortools_scheduler",
                    "enable_dynamic_duty_roles",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Surge Alerts & Instructor Notifications",
            {
                "fields": (
                    "tow_surge_threshold",
                    "instruction_surge_threshold",
                    "instruction_max_students_per_instructor",
                    "instructors_email",
                ),
                "description": (
                    "<strong>instructors_email</strong>: When a duty instructor accepts students "
                    "at or above the <em>Instruction Surge Threshold</em> configured below, a "
                    "surge notification email is sent to this address asking for a volunteer surge "
                    "instructor. Set it to your instructors mailing list (e.g. "
                    "instructors@skylinesoaring.org). Leave blank to suppress the alert."
                    "<br><br>"
                    "<strong>Tow / instruction surge thresholds</strong>: These are used by the "
                    "ops-intent surge alert system. When members sign up on the ops-intent calendar "
                    "and the count reaches or exceeds the configured threshold, an alert email is "
                    "sent to the respective mailing list (tow pilots or instructors). The "
                    "<em>Instruction Surge Threshold</em> also controls when the instructors_email "
                    "alert above fires. This is a separate mechanism from the ops-intent pathway."
                    "<br><br>"
                    "<strong>Instruction max students per instructor</strong>: Hard cap for accepted "
                    "students per instructor on a duty day. Example: threshold 3 + max 9 means the "
                    "system asks for surge help when there are 3 instruction requests, but instructors can keep "
                    "accepting until they each reach 9."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Instruction Request Window",
            {
                "fields": (
                    "restrict_instruction_requests_window",
                    "instruction_request_max_days_ahead",
                ),
                "description": (
                    "Configure how far in advance students may request instruction on the duty roster calendar. "
                    "<br><br>"
                    "When <strong>Restrict instruction request window</strong> is enabled, students can only "
                    "submit an instruction request within the configured number of days before the duty date. "
                    "For example, set to 14 days to enforce a 2-week advance-request limit. "
                    "Disable to allow students to request instruction at any time in advance."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Role Terminology",
            {
                "fields": (
                    "duty_officer_title",
                    "assistant_duty_officer_title",
                    "towpilot_title",
                    "surge_towpilot_title",
                    "instructor_title",
                    "commercial_pilot_title",
                    "secretary_title",
                    "treasurer_title",
                    "surge_instructor_title",
                    "membership_manager_title",
                    "equipment_manager_title",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Operational Calendar",
            {
                "fields": (
                    "operations_start_period",
                    "operations_end_period",
                ),
                "description": (
                    "Configure when your club typically operates each year. This affects duty roster generation - "
                    "only weekends within the operational season will be scheduled automatically. "
                    "💡 Examples: 'First weekend of May', '1st weekend of Apr', '2nd weekend Dec', 'Last weekend in October'. "
                    "By default, these fields are pre-filled. To include all dates year-round, delete both values and leave them blank."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "⚠️ Duty Roster Announcements (DEPRECATED)",
            {
                "fields": ("duty_roster_announcement",),
                "description": (
                    "<strong>⚠️ DEPRECATED:</strong> This field is deprecated as of Issue #551. "
                    "Use the new rich HTML editor in the Duty Roster app instead. "
                    "Rostermeisters can access it via the 'Edit Announcement' button on the duty calendar. "
                    "This field will be removed in a future release. "
                    "NOTE: The URL path should be kept in sync with duty_roster/urls.py."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Advanced Options",
            {
                "fields": (
                    "allow_glider_reservations",
                    "allow_two_seater_reservations",
                    "max_reservations_per_year",
                    "reservation_limit_period",
                    "max_reservations_per_month",
                    "allow_towplane_rental",
                    "waive_tow_fee_on_retrieve",
                    "waive_rental_fee_on_retrieve",
                    "redaction_notification_dedupe_minutes",
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Billing Rules",
            {
                "fields": (
                    "billing_app_enabled",
                    "club_accounting_enabled",
                    "club_accounting_start_date",
                    "billing_rules_enabled",
                    "instructor_time_charges_enabled",
                    "billing_pricing_mode",
                    "minimum_billable_rental_minutes",
                    "default_tow_discount_percent",
                    "default_instructor_rate_multiplier",
                ),
                "description": (
                    "The books' start date is set on the Finances Setup page "
                    "under Club Finances. "
                    "The billing app switch controls access to the member ledger and "
                    "automatic ledger posting. The remaining settings only apply when "
                    "the billing app is enabled. "
                    "Enable configurable billing rules keyed by membership status. "
                    "When enabled, membership-specific modifiers can adjust tow, "
                    "rental, and instruction billing behavior. "
                    "<br><br>"
                    "<strong>Example setup</strong>: set pricing mode to <em>Matrix</em>, "
                    "set minimum billable rental minutes to <strong>20</strong>, then "
                    "configure status + glider overrides so a junior status can be "
                    "<strong>$0.00/hr</strong> on selected gliders while other gliders keep "
                    "their normal rates."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Visiting Pilot Management",
            {
                "fields": (
                    "visiting_pilot_enabled",
                    "visiting_pilot_status",
                    "visiting_pilot_welcome_text",
                    "visiting_pilot_require_ssa",
                    "visiting_pilot_require_rating",
                    "visiting_pilot_auto_approve",
                    "visiting_pilot_max_visits_per_year",
                    "visiting_pilot_token",
                    "visiting_pilot_token_created",
                ),
                "description": (
                    "Configure quick signup for visiting pilots. Enable to allow pilots from other clubs "
                    "to register quickly via QR code. Set requirements and membership status assignment. "
                    "The security token makes signup URLs unguessable to prevent spam/abuse."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Membership Application Settings",
            {
                "fields": (
                    "membership_application_enabled",
                    "membership_application_require_emergency_contact",
                    "new_member_status",
                    "membership_application_terms",
                ),
                "description": (
                    "Configure the membership application form. Enable to allow prospective members "
                    "to submit applications online, and set custom terms and conditions. "
                    "Membership applications currently require manual review in the admin."
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "Mail Server Configuration",
            {
                "fields": ("manual_whitelist",),
                "description": (
                    "Email whitelist for trusted non-members. Enter one email address per line. "
                    "These addresses can send to mailing lists alongside club members. "
                    "Use for former members, vendors, partners, or other trusted contacts. "
                    "Example: bob@example.com"
                ),
                "classes": ("collapse",),
            },
        ),
        (
            "📷 Webcam Integration",
            {
                "fields": ("webcam_snapshot_url",),
                "description": (
                    "<strong>Webcam snapshot URL</strong>: Paste the full URL (including any "
                    "username/password) used to retrieve a JPEG snapshot from your club's webcam. "
                    "This URL is stored only in the database and is <em>never</em> sent to members' "
                    "browsers — the Django server fetches it and serves the image bytes through "
                    "<code>/webcam/snapshot/</code>, which requires an active-member login. "
                    "Leave blank to hide the Webcam link from the navigation menu entirely. "
                    "Supports both <code>http://</code> and <code>https://</code> camera endpoints."
                ),
                "classes": ("collapse",),
            },
        ),
    )

    @admin.action(description="Regenerate visiting pilot security token")
    def regenerate_visiting_pilot_token(self, request, queryset):
        """Admin action to regenerate visiting pilot security tokens."""
        from django.contrib import messages

        for config in queryset:
            old_token = config.visiting_pilot_token
            new_token = config.refresh_visiting_pilot_token()
            messages.success(
                request,
                f"Regenerated visiting pilot token: {old_token} → {new_token}. "
                f"All existing QR codes and links need to be updated.",
            )

    admin_helper_message = "Site configuration: central site settings. Only the Webmaster should edit these values."


@admin.register(MembershipStatus)
class MembershipStatusAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "name",
        "is_active",
        "can_be_pilot",
        "can_be_passenger",
        "sort_order",
        "created_at",
    )
    list_editable = (
        "is_active",
        "can_be_pilot",
        "can_be_passenger",
        "sort_order",
    )
    list_filter = ("is_active", "created_at")
    search_fields = ("name", "description")
    ordering = ("sort_order", "name")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "key",
                    "name",
                    "is_active",
                    "can_be_pilot",
                    "can_be_passenger",
                    "sort_order",
                    "description",
                )
            },
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )

    readonly_fields = ("key", "created_at", "updated_at")

    def has_change_permission(self, request, obj=None):
        # Only allow Webmaster or superuser to edit membership statuses
        return has_admin_model_permission(
            request.user, "siteconfig", "membershipstatus", "change"
        ) or has_preview_group(request.user, "Member Managers")

    def has_add_permission(self, request):
        # Only allow Webmaster or superuser to add membership statuses
        return has_admin_model_permission(
            request.user, "siteconfig", "membershipstatus", "add"
        ) or has_preview_group(request.user, "Member Managers")

    def has_delete_permission(self, request, obj=None):
        # Only allow Webmaster or superuser to delete membership statuses
        return has_admin_model_permission(
            request.user, "siteconfig", "membershipstatus", "delete"
        )

    def delete_model(self, request, obj):
        """Override delete to check if status is in use by any members."""
        from django.contrib import messages

        from members.models import Member

        member_count = Member.objects.filter(membership_status=obj.name).count()
        if member_count > 0:
            messages.error(
                request,
                f'Cannot delete "{obj.name}" - {member_count} members currently have this status. '
                f"Change their status first, then delete this membership status.",
            )
            return

        super().delete_model(request, obj)
        from django.contrib import messages

        messages.success(
            request, f'Successfully deleted membership status "{obj.name}".'
        )

    def delete_queryset(self, request, queryset):
        """Override bulk delete to check if any statuses are in use."""
        from django.contrib import messages

        from members.models import Member

        for obj in queryset:
            member_count = Member.objects.filter(membership_status=obj.name).count()
            if member_count > 0:
                messages.error(
                    request,
                    f'Cannot delete "{obj.name}" - {member_count} members currently have this status.',
                )
                return

        # If we get here, none are in use
        deleted_names = [obj.name for obj in queryset]
        queryset.delete()
        messages.success(
            request,
            f"Successfully deleted membership statuses: {', '.join(deleted_names)}.",
        )

    admin_helper_message = (
        "Membership Statuses: Configure the available membership statuses for your club. "
        "Active statuses allow members to access member-only features. "
        "Sort order controls the display order in dropdowns (lower numbers first). "
        "⚠️ Be careful when deleting statuses - existing members may be using them!"
    )


@admin.register(MembershipStatusRoleMapping)
class MembershipStatusRoleMappingAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "status_identity",
        "role",
        "enabled",
        "affected_member_count",
        "updated_at",
    )
    list_editable = ("enabled",)
    list_filter = ("enabled", "membership_status")
    search_fields = ("membership_status__name", "membership_status__key", "role__name")
    autocomplete_fields = ("membership_status", "role")
    readonly_fields = ("reconciliation_preview", "created_at", "updated_at")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "membership_status",
                    "role",
                    "enabled",
                    "reconciliation_preview",
                )
            },
        ),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(description="Membership status")
    def status_identity(self, obj):
        status = obj.membership_status
        return f"{status.key} ({status.name})"

    @admin.display(description="Affected members")
    def affected_member_count(self, obj):
        from members.models import Member

        return Member.objects.filter(
            membership_status=obj.membership_status.name
        ).count()

    @admin.display(description="Reconciliation preview")
    def reconciliation_preview(self, obj):
        if obj is None or not obj.pk:
            return "Save the mapping before previewing its impact."

        from members.models import Member
        from members.services.status_role_reconciliation import plan

        grants = revokes = ambiguous = unexplained = 0
        for member in Member.objects.filter(
            membership_status=obj.membership_status.name
        ).order_by("pk"):
            current_plan = plan(member)
            grants += len(current_plan.grants)
            revokes += len(current_plan.revokes)
            ambiguous += bool(current_plan.issues)
            unexplained += bool(current_plan.unexplained_group_ids)
        summary = (
            f"Members: {self.affected_member_count(obj)}\n"
            f"Planned status grants: {grants}\n"
            f"Planned status revokes: {revokes}\n"
            f"Ambiguous members: {ambiguous}\n"
            f"Members with unexplained groups: {unexplained}\n\n"
            "Use reconcile_status_roles --dry-run for the detailed report."
        )
        return format_html("<pre style='white-space: pre-wrap'>{}</pre>", summary)

    def _has_mapping_admin_permission(self, request):
        return request.user.is_superuser or has_preview_group(
            request.user, "Webmasters"
        )

    def has_module_permission(self, request):
        return self._has_mapping_admin_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_mapping_admin_permission(request)

    def has_change_permission(self, request, obj=None):
        return self._has_mapping_admin_permission(request)

    def has_add_permission(self, request):
        return self._has_mapping_admin_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self._has_mapping_admin_permission(request)

    def save_model(self, request, obj, form, change):
        from siteconfig.audit import actor_scope

        with actor_scope(request.user):
            super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        from siteconfig.audit import actor_scope

        with actor_scope(request.user):
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from siteconfig.audit import actor_scope

        with actor_scope(request.user):
            queryset.delete()


@admin.register(MembershipStatusRoleMappingEvent)
class MembershipStatusRoleMappingEventAdmin(admin.ModelAdmin):
    list_display = (
        "timestamp",
        "action",
        "status_key",
        "status_name",
        "role_key",
        "role_name",
        "enabled",
        "actor_username",
    )
    list_filter = ("action", "enabled", "timestamp")
    search_fields = (
        "status_key",
        "status_name",
        "role_key",
        "role_name",
        "actor_username",
    )
    readonly_fields = tuple(
        field.name for field in MembershipStatusRoleMappingEvent._meta.fields
    )
    ordering = ("-timestamp", "-pk")

    def has_module_permission(self, request):
        return request.user.is_superuser or has_preview_group(
            request.user, "Webmasters"
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MembershipBillingRule)
class MembershipBillingRuleAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "membership_status",
        "tow_discount_percent",
        "tow_hookup_fee_override",
        "tow_rate_per_1000ft_override",
        "glider_rental_rate_per_hour_override",
        "instruction_flat_fee_per_flight",
        "charge_instruction_per_instructed_flight",
        "instructor_rate_multiplier",
        "is_active",
        "updated_at",
    )
    list_editable = (
        "tow_discount_percent",
        "tow_hookup_fee_override",
        "tow_rate_per_1000ft_override",
        "glider_rental_rate_per_hour_override",
        "instruction_flat_fee_per_flight",
        "charge_instruction_per_instructed_flight",
        "instructor_rate_multiplier",
        "is_active",
    )
    list_filter = ("is_active",)
    search_fields = ("membership_status__name",)
    ordering = ("membership_status__sort_order", "membership_status__name")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "membership_status",
                    "is_active",
                )
            },
        ),
        (
            "Billing Modifiers",
            {
                "fields": (
                    "tow_discount_percent",
                    "instructor_rate_multiplier",
                    "tow_hookup_fee_override",
                    "tow_rate_per_1000ft_override",
                    "glider_rental_rate_per_hour_override",
                    "instruction_flat_fee_per_flight",
                    "charge_instruction_per_instructed_flight",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    readonly_fields = ("created_at", "updated_at")

    def _has_webmaster_permission(self, request):
        return request.user.is_superuser or has_preview_group(
            request.user, "Webmasters"
        )

    def has_change_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    def has_add_permission(self, request):
        return self._has_webmaster_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    admin_helper_message = (
        "Membership Billing Rules: Optional per-membership-status pricing modifiers "
        "for tow discounts and matrix-mode absolute tow/rental/instruction rules."
    )


@admin.register(MembershipGliderRentalRule)
class MembershipGliderRentalRuleAdmin(AdminHelperMixin, admin.ModelAdmin):
    list_display = (
        "membership_status",
        "glider",
        "hourly_rate_override",
        "is_active",
        "updated_at",
    )
    list_editable = ("hourly_rate_override", "is_active")
    list_filter = ("is_active", "membership_status")
    search_fields = ("membership_status__name", "glider__n_number", "glider__model")
    ordering = (
        "membership_status__sort_order",
        "membership_status__name",
        "glider__n_number",
    )

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "membership_status",
                    "glider",
                    "hourly_rate_override",
                    "is_active",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    readonly_fields = ("created_at", "updated_at")

    def _has_webmaster_permission(self, request):
        return request.user.is_superuser or has_preview_group(
            request.user, "Webmasters"
        )

    def has_change_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    def has_add_permission(self, request):
        return self._has_webmaster_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    admin_helper_message = (
        "Membership Glider Rental Rules: Optional per-status per-glider hourly "
        "rental overrides for matrix billing mode. Example: Junior + Glider X = "
        "$0.00/hr while other junior gliders still use status-wide or base rates."
    )


@admin.register(EmailAlias)
class EmailAliasAdmin(AdminHelperMixin, admin.ModelAdmin):
    admin_helper_message = (
        "Email aliases are synchronized to the mail server about once per minute."
    )
    list_display = ("name", "destination", "description", "is_active")
    list_editable = ("is_active",)
    search_fields = ("name", "destination", "description")
    list_filter = ("is_active",)

    def _has_webmaster_permission(self, request):
        return (
            request.user.is_superuser
            or request.user.groups.filter(name="Webmasters").exists()
        )

    def has_view_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    def has_add_permission(self, request):
        return self._has_webmaster_permission(request)

    def has_change_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)


@admin.register(MailingList)
class MailingListAdmin(AdminHelperMixin, admin.ModelAdmin):
    """Admin interface for managing mailing lists."""

    form = MailingListAdminForm
    list_display = (
        "name",
        "description",
        "is_active",
        "bypass_whitelist",
        "criteria_display",
        "subscriber_count",
        "sort_order",
    )
    list_editable = ("is_active", "bypass_whitelist", "sort_order")
    list_filter = ("is_active", "bypass_whitelist")
    search_fields = ("name", "description")
    ordering = ("sort_order", "name")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "description",
                    "is_active",
                    "sort_order",
                )
            },
        ),
        (
            "Membership Criteria",
            {
                "fields": ("criteria_select",),
                "description": "Select which members should be included in this list. "
                "Members matching ANY selected criterion will be subscribed.",
            },
        ),
        (
            "Whitelist Bypass",
            {
                "fields": ("bypass_whitelist",),
                "description": "⚠️ Enable this to allow mail from ANY sender "
                "(not just club members). Use for service accounts like treasurer@ "
                "or webmaster@ that need to receive external verification emails. "
                "SPF PASS is still required, but spam may get through.",
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="Criteria")
    def criteria_display(self, obj):
        """Show criteria as comma-separated list."""
        criteria = obj.get_criteria_display()
        if not criteria:
            return format_html('<span style="color: #999;">None</span>')
        return ", ".join(criteria)

    @admin.display(description="Subscribers")
    def subscriber_count(self, obj):
        """
        Show count of subscribers with link to preview.

        Note: This causes N+1 queries in the admin list view, but this is
        acceptable because: (1) admin has low traffic, (2) mailing lists
        are a small dataset, and (3) criteria are dynamic requiring
        different queries for each list.
        """
        count = obj.get_subscriber_count()
        return format_html(
            '<span title="Click list name to see subscribers">{}</span>', count
        )

    def _has_webmaster_permission(self, request, action="change"):
        """Check if user has webmaster-level permission."""
        return has_admin_model_permission(
            request.user, "siteconfig", "mailinglist", action
        )

    def has_change_permission(self, request, obj=None):
        return self._has_webmaster_permission(request, "change")

    def has_add_permission(self, request):
        return self._has_webmaster_permission(request, "add")

    def has_delete_permission(self, request, obj=None):
        return self._has_webmaster_permission(request, "delete")

    admin_helper_message = (
        "Mailing Lists: Configure email lists for your club's mail server. "
        "Each list can include members matching one or more criteria (using OR logic). "
        "The API at /members/api/email-lists/ returns subscriber emails for each active list."
    )


@admin.register(ChargeableItem)
class ChargeableItemAdmin(AdminHelperMixin, admin.ModelAdmin):
    """
    Admin interface for managing chargeable items catalog.

    Issue #66: Aerotow retrieve fees
    Issue #413: Miscellaneous charges
    """

    list_display = (
        "name",
        "price_display",
        "unit",
        "allows_decimal_quantity",
        "is_active",
        "sort_order",
    )
    list_editable = ("is_active", "sort_order")
    list_filter = ("is_active", "unit")
    search_fields = ("name", "description")
    ordering = ("sort_order", "name")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "price",
                    "unit",
                    "allows_decimal_quantity",
                    "is_active",
                    "sort_order",
                )
            },
        ),
        (
            "Details",
            {
                "fields": ("description",),
                "classes": ("collapse",),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="Price")
    def price_display(self, obj):
        """Display price with unit."""
        # Format the price first, then pass to format_html
        # (format_html doesn't support format specifiers like {:.2f})
        formatted_price = f"{obj.price:.2f}"
        if obj.unit == ChargeableItem.UnitType.HOUR:
            return format_html("${}/hour", formatted_price)
        return format_html("${}", formatted_price)

    def _has_webmaster_permission(self, request):
        """Check if user has webmaster-level permission."""
        return request.user.is_superuser or has_preview_group(
            request.user, "Webmasters"
        )

    def has_change_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    def has_add_permission(self, request):
        return self._has_webmaster_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self._has_webmaster_permission(request)

    admin_helper_message = (
        "Chargeable Items: Catalog of merchandise and service charges. "
        "Add items like t-shirts, logbooks, or service fees like aerotow retrieves. "
        "For time-based charges (like retrieve tach time), set unit to 'Per Hour' and enable decimal quantities."
    )
