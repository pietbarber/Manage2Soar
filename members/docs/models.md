# Members App Models

This document describes the models in the `members` app and their relationships. See the database schema below for a visual overview.

## Database Schema

```mermaid
erDiagram
    Member {
        int id PK
        string username UK
        string email
        string first_name
        string last_name
        string middle_initial
        string name_suffix
        string nickname
        string phone
        string mobile_phone
        string emergency_contact
        string address
        string city
        string state_code
        string state_freeform
        string zip_code
        string country
        string membership_status
        string SSA_member_number
        string glider_rating
        text public_notes
        text private_notes
        image profile_photo
        image profile_photo_medium
        image profile_photo_small
        boolean instructor
        boolean towpilot
        boolean duty_officer
        boolean assistant_duty_officer
        boolean director
        boolean treasurer
        boolean secretary
        boolean webmaster
        boolean member_manager
        boolean rostermeister
        boolean safety_officer
        string legacy_username
        datetime date_joined
        int last_updated_by_id FK
        string pilot_certificate_number
        date private_glider_checkride_date
        string home_club
        json contact_visibility
        string pending_email
        datetime pending_email_requested_at
    }

    EmergencyContact {
        int id PK
        int member_id FK
        string name
        string relationship "nullable/optional"
        string home_phone "nullable/optional"
        string mobile_phone "nullable/optional"
        string preferred_contact_method "home_phone/mobile_phone/email/other"
        string preferred_contact_details "nullable/optional"
        text address "nullable/optional"
        datetime created_at
        datetime updated_at
    }

    MembershipApplication {
        int id PK
        uuid application_id UK
        string status
        datetime submitted_at
        datetime last_updated
        int reviewed_by_id FK
        datetime reviewed_at
        string first_name
        string middle_initial
        string last_name
        string name_suffix
        string email
        string phone
        string mobile_phone
        string address_line1
        string address_line2
        string city
        string state
        string zip_code
        string country
        string emergency_contact_name
        string emergency_contact_relationship
        string emergency_contact_phone
        string pilot_certificate_number
        boolean has_private_pilot
        boolean has_commercial_pilot
        boolean has_cfi
        string glider_rating
        int total_flight_hours
        int glider_flight_hours
        int recent_flight_hours
        string ssa_member_number
        text previous_club_memberships
        boolean previous_member_at_this_club
        text previous_membership_details
        boolean insurance_rejection_history
        text insurance_rejection_details
        boolean club_rejection_history
        text club_rejection_details
        boolean aviation_incidents
        text aviation_incident_details
        text soaring_goals
        text availability
        boolean agrees_to_terms
        boolean agrees_to_safety_rules
        boolean agrees_to_financial_obligations
        text additional_comments
        text admin_notes
        int waitlist_position
        int member_account_id FK
    }

    Biography {
        int id PK
        int member_id FK
        text content
        image uploaded_image
        datetime updated_at
    }

    Badge {
        int id PK
        string name UK
        image image
        text description
        int order
        int parent_badge_id FK "nullable - for legs"
    }

    MemberBadge {
        int id PK
        int member_id FK
        int badge_id FK
        date date_awarded
        text notes
    }

    KioskToken {
        int id PK
        int user_id FK
        string token UK
        string name
        string device_fingerprint "nullable"
        bool is_active
        datetime created_at
        datetime last_used_at "nullable"
        string last_used_ip "nullable"
        string landing_page
        text notes
    }

    KioskAccessLog {
        int id PK
        int kiosk_token_id FK "nullable for failed token lookups"
        string token_value
        datetime timestamp
        string ip_address "nullable"
        text user_agent
        string device_fingerprint
        string status
        text details
    }

    Badge ||--o{ Badge : parent_badge
    Member ||--o| Biography : has_biography
    Member ||--o{ EmergencyContact : emergency_contacts
    Member ||--o{ MemberBadge : earned_badges
    Badge ||--o{ MemberBadge : awarded_to_members
    Member ||--o{ Member : last_updated_by
    Member ||--o| MembershipApplication : created_from_application
    Member ||--o{ MembershipApplication : reviewed_applications
    Member ||--o{ KioskToken : kiosk_tokens
    KioskToken o|--o{ KioskAccessLog : access_logs
    Member ||--o{ SafetyReport : submitted_reports
    Member ||--o{ SafetyReport : reviewed_by
    SafetyReport {
        int id PK
        int reporter_id FK "nullable for anonymous"
        boolean is_anonymous
        text observation
        date observation_date
        string location
        string status "new/reviewed/in_progress/resolved/closed"
        int reviewed_by_id FK
        datetime reviewed_at
        text officer_notes
        text actions_taken
        datetime created_at
        datetime updated_at
    }
```

`Member.state_code` stores a two-letter US state or territory code, including
District of Columbia (`DC`) and USPS APO regions (`AA`, `AE`, and `AP`).
Values that do not fit the controlled choices are retained in
`Member.state_freeform`.

## Models

### `Member`
- Extends Django's `AbstractUser`.
- Stores all member profile data, authentication info, and group/role logic.
- Nonblank email addresses are unique within each tenant, ignoring case and surrounding Unicode whitespace, including inactive members and superusers. Multiple blank addresses are permitted; usernames remain unique account identifiers.
- The database enforces normalized email uniqueness. Creation and actual email edits store the database-normalized address; unrelated saves preserve historical email spelling so pending confirmation and recovery tokens remain valid.
- Audit and reconcile existing shared addresses before applying migration `0060`; see the [email uniqueness rollout](../../docs/runbooks/member-email-uniqueness.md).
- Methods for profile image, display name, group syncing, and status.
- Includes `home_club` field for visiting pilots from other soaring clubs.
- Stores per-field email, phone, and address visibility preferences in `contact_visibility`.
- `contact_visibility` stores optional per-field values of `share` or `hide` for email, phone, and address. An omitted key is the effective `inherit` state and uses the site default; `share` and `hide` override it.
- `pending_email` and `pending_email_requested_at` hold an email change until the member confirms the emailed link. The current email remains unchanged until confirmation.
- Can be linked to a `MembershipApplication` that created the account.
- **Performance Optimization (Issue #285)**: Added database indexes on `membership_status` and `(last_name, first_name)` for faster filtering and sorting in logsheet operations.
- **Photo Thumbnails (Issue #286)**: Added `profile_photo_medium` (200x200) and `profile_photo_small` (64x64) fields for optimized page loading. Thumbnails are auto-generated when photos are uploaded via admin. URL properties (`profile_image_url_medium`, `profile_image_url_small`) provide graceful fallback chains.
- **Contact Privacy (Issue #1034)**: `contact_visibility` is a JSON map of per-field sharing preferences (`email`, `phone`, `address`) where `share` and `hide` override the club default; unset values fall back to the `share_member_*_by_default` site configuration. The legacy `redact_contact=True` value is migrated to `hide` for all three fields.

See also: [Redaction of Personal Contact Information](redaction.md)

### `EmergencyContact`
- Structured emergency contact for a member (Issue #1035), the source of truth for emergency contacts.
- Linked to `Member` via `member` FK (`related_name="emergency_contacts"`); a member may have zero or many.
- All contact fields (`name` required, the rest optional) plus a `preferred_contact_method` choice and free-form `preferred_contact_details`.
- Replaces the legacy free-text `Member.emergency_contact`, which remains display-only during migration.
- Admin/member management and exports use the structured records; a dedicated inline admin workflow remains part of the profile rebuild scope.

### `MembershipApplication`
- Stores membership applications from non-logged-in users (Issue #245).
- Comprehensive application form with personal info, aviation experience, and club history.
- Status tracking: pending, under review, additional information needed, approved, waitlisted, rejected, withdrawn.
- Links to `Member` account upon approval via `member_account` field.
- Includes waitlist management with position tracking.
- Administrative notes and review tracking for membership managers.

### `Biography`
- Stores member biographies, including rich text and upload path logic.
- Linked to `Member` via a one-to-one field.

### `Badge`
- Represents a badge that can be earned by a member.
- Includes badge name, description, and image.
- **Leg Support (Issue #560)**: Optional `parent_badge` FK allows badges to be designated as "legs" of a parent badge.
  - Example: "Silver Duration" is a leg of "FAI Silver Badge"
  - On the badge board, legs are suppressed for members who have already earned the parent badge.
  - This prevents showing redundant leg achievements when the full badge has been earned.

### `MemberBadge`
- Through model linking `Member` and `Badge`.
- Tracks which badges a member has earned and when.

### `KioskToken`
- Passwordless authentication token for dedicated kiosk devices (Issue #364).
- Bound to a role account and optionally device-fingerprinted for security.
- Tracks activation, last use metadata, and post-login landing page.

### `KioskAccessLog`
- Audit log of kiosk authentication attempts.
- Captures success/failure status, token used, IP/device context, and details.

### `SafetyReport`
- Stores safety observations, suggestions, and near-miss reports from members.
- Supports fully anonymous submissions: when `is_anonymous=True`, the `reporter` field is intentionally left null to honor anonymity.
- Reports go through a status workflow: new → reviewed → in_progress → resolved → closed.
- Safety officers (members with `safety_officer=True`) can review reports, add notes, and track actions taken.
- Linked to `Member` via optional `reporter` FK (null for anonymous) and `reviewed_by` FK.
- Uses TinyMCE HTMLField for rich text observations and officer notes.

## Also See
- [README.md](README.md)
- [decorators.md](decorators.md)
- [pipeline.md](pipeline.md)
- [views.md](views.md)
- [management.md](management.md)
- [tests.md](tests.md)
- [forms.md](forms.md)
