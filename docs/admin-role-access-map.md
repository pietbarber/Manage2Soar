# Django admin access by role

This map records the menu and model actions for the seeded Django groups after the changes in this branch. It was generated with Django's admin registry against a disposable database built from migrations. Each row assumes an active staff account with only the named group and no direct grants. Group membership alone does not replace Django's staff entry check. The staff-only and superuser rows provide reference points.

**V** means view, **A** add, **C** change, and **D** delete. These are model-level menu actions. Individual records, protected fields, singleton settings, and workflow state can impose additional checks. A tenant's edited grants, direct permissions, and combinations of groups can change the result. For CMS Pages, list visibility follows Django model grants. Editing a specific page requires the page policy to allow it. An active staff account with inactive club membership can browse with an explicit model grant. To edit a page, it needs a page-specific editor grant or superuser authority. Member-facing pages such as Billing are outside this table.

## Legacy access and migration

| Surface | Before | Current policy |
| --- | --- | --- |
| Admin entry link | Staff flag or a role with admin metadata | Same entry check as Django admin |
| Private CMS page roles | Stored role names matched member booleans | Canonical names resolve through Group membership and immutable role metadata keys. Existing rows still work with their stored values. |
| CMS model admin | Model permissions and Webmaster fallback for several actions | Pages, documents, homepage content and images, and page-role restrictions use their mapped model grants |
| Homepage editor | Webmaster fallback | `cms.change_homepagecontent` |
| Site Configuration, membership statuses and mailing list writes | Model grants with a Webmaster fallback | Mapped model grants. Membership status add and change retain the existing Member Managers group rule. |
| Duty Roster Message admin | Add depended on singleton state alone, and delete was unconditional after admin entry | Add and delete require Django model grants. Add still checks singleton state. |

## Private CMS page audiences

| Existing page restriction | Effective audience |
| --- | --- |
| Instructor | Instructor Admins group |
| Director | Directors group |
| Webmaster | Webmasters group |
| Secretary | Secretary group |
| Treasurer | Treasurer group |
| Member Manager | Member Managers group |
| Rostermeister | Rostermeisters group |
| Towpilot, Duty Officer, Assistant Duty Officer | Towpilots, Duty Officers, Assistant Duty Officers groups respectively |
| Any Active Member | Existing active-member policy, including the kiosk exception |

Private pages still apply the existing membership and ancestor rules. Matching any configured audience can grant viewing. Explicit page editor grants remain individual. The CMS edit permission and its existing edit-implies-view behavior still apply. Group names may be edited without changing the stable role keys.

## Additional page and action grants

| Role | Access from this migration |
| --- | --- |
| Webmasters | Create top-level CMS pages, promote pages to the navbar, sign external PDF links, view and delete PDF cache entries, manage fleet maintenance and oil changes, and administer written tests, presets and questions |
| Duty Officers | Manage visiting pilots, add member charges in admin and issue commercial tickets. Existing finance grants also permit ticket access. |
| Assistant Duty Officers | CMS audience only. No commercial ticket grant. |
| Towpilots | My Tow Logbook and the Towpilot CMS audience |
| Visiting Pilot Managers | Manage visiting pilots |
| Written Test Administrators | Start unassigned tests, view recent tests, delete any attempt and delete any pending assignment |
| Chief Flight Instructor (if present) | Manage presets. Deletion requires its own permission. |
| Member Managers | Manage eligible members with the change-member permission. Protected accounts and identity changes retain additional safeguards. |
| Aircraft meisters | Existing per-aircraft assignments still apply independently of the two fleet grants. |

## Rollout and revocation

The two new administrator groups for visiting pilots and written tests receive existing staff once. New staff need explicit grants. Removing staff status alone leaves these group memberships intact. Review and revoke them separately during offboarding. The migration records their source and preserves assignments on rollback. Review any existing group with a conflicting new name before migrating.

Operational qualifications and legacy role fields still feed membership synchronization. Change the originating qualification or flag to remove a synchronized grant. Independent manual or status grants survive that change. The fields are retained for scheduling, synchronization and privileged-account safeguards. Django staff status controls admin entry. Membership, active account, preview and object restrictions continue to apply.

Before deployment, compare tenant grants and assignments with the [release runbook](runbooks/roles-permissions-release.md). This inventory uses synthetic accounts.

## Seeded menu inventory

### staff-only


### assistant_duty_officers


### directors

- **Cms** — CMS Pages (VC)
- **Members** — Membership Applications (V)

### duty_officers

- **Logsheet** — Member Charges (A)

### instructor_admins

- **Instructors** — Syllabus documents (VACD), Training lessons (VACD), Training phases (VACD)
- **Knowledge Test** — Question categorys (VACD), Questions (VACD), Test Presets (V), Written test answers (V), Written test attempts (V), Written test templates (VACD)

### member_managers

- **Cms** — Site Feedback (VACD), Visitor Contacts (VCD)
- **Members** — Badges (V), Biographies (VACD), Member badges (VACD), Membership Applications (VC), Users (VACD)

### rostermeisters

- **Duty_Roster** — Duty assignments (VACD), Duty avoidances (VACD), Duty pairings (VACD), Duty preferences (VACD), Duty swap offers (VACD), Duty swap requests (VACD), Glider reservations (VACD), Instruction slots (VACD), Member blackouts (VACD), Ops intents (VACD)
- **Members** — Users (V)

### safety_officers

- **Members** — Safety Reports (VC)

### secretary

- **Cms** — CMS Pages (VC)

### towpilots


### treasurer


### visiting_pilot_managers


### webmasters

- **Cms** — CMS Documents (VACD), CMS Page Content (VACD), CMS Page Images (VACD), CMS Pages (VACD), External PDF Cache Entries (VD), Page Role Permissions (VACD), Site Feedback (VACD), Visitor Contacts (VCD)
- **Knowledge Test** — Test Presets (ACD)
- **Logsheet** — Aircraft meisters (VACD), Airfields (VACD), Flights (VACD), Gliders (VACD), Logsheet closeouts (VACD), Logsheet payments (VACD), Logsheets (VACD), Maintenance deadlines (VACD), Maintenance issues (VACD), Member Charges (VACD), Revision logs (VACD), Towplane Charge Schemes (VACD), Towplane Charge Tiers (VACD), Towplane closeouts (VACD), Towplanes (VACD)
- **Members** — Badges (VACD), Biographies (VACD), Membership Applications (VC)
- **Siteconfig** — Chargeable Items (VACD), Email Aliases (VACD), Mailing Lists (VACD), Membership Billing Rules (ACD), Membership Glider Rental Rules (ACD), Membership Statuses (VACD), Membership status role mapping events (V), Membership status role mappings (VACD), Site configurations (VAC)

### written_test_administrators


### superuser

- **Authentication and Authorization** — Groups (VACD)
- **Axes** — Access attempts (VCD), Access failures (VCD), Access logs (VCD)
- **Billing** — Accounts (VAC), Billing period events (VACD), Billing periods (VACD), Club obligations (VACD), Flight charge snapshots (V), Journal entries (V), Ledger entrys (V), Ledgers (VACD)
- **Cms** — CMS Documents (VACD), CMS Page Content (VACD), CMS Page Images (VACD), CMS Pages (VACD), External PDF Cache Entries (VD), Page Role Permissions (VACD), Site Feedback (VACD), Visitor Contacts (VCD)
- **Duty_Roster** — Duty Roster Message (VACD), Duty assignments (VACD), Duty avoidances (VACD), Duty pairings (VACD), Duty preferences (VACD), Duty qualification requirements (VACD), Duty role definitions (VACD), Duty swap offers (VACD), Duty swap requests (VACD), Glider reservations (VACD), Instruction slots (VACD), Member blackouts (VACD), Member duty qualifications (VACD), Ops intents (VACD)
- **Instructors** — Club qualification types (VACD), Ground instructions (VACD), Instruction reports (VACD), Lesson scores (VACD), Member qualifications (VACD), Qualification permission grants (VACD), Syllabus documents (VACD), Training lessons (VACD), Training phases (VACD)
- **Knowledge Test** — Question categorys (VACD), Questions (VACD), Test Presets (VACD), Written test answers (VACD), Written test attempts (VACD), Written test templates (VACD)
- **Logsheet** — Aircraft meisters (VACD), Airfields (VACD), Commercial passengers (VACD), Commercial rides (VACD), Commercial tickets (VACD), Flights (VACD), Gliders (VACD), Logsheet closeouts (VACD), Logsheet payments (VACD), Logsheet towplanes (VACD), Logsheets (VACD), Maintenance deadlines (VACD), Maintenance issues (VACD), Member Charges (VACD), Revision logs (VACD), Towplane Charge Schemes (VACD), Towplane Charge Tiers (VACD), Towplane closeouts (VACD), Towplane rental charges (VACD), Towplanes (VACD)
- **Members** — Badges (VACD), Biographies (VACD), Kiosk Access Logs (V), Kiosk Tokens (VACD), Member badges (VACD), Member role assignment events (V), Member tags (VACD), Membership Applications (VC), Safety Reports (VACD), Users (VACD), Visiting Pilot Visits (VCD)
- **Notifications** — Notifications (VACD)
- **Python Social Auth** — Associations (VACD), Nonces (VACD), User social auths (VACD)
- **Siteconfig** — Chargeable Items (VACD), Email Aliases (VACD), Mailing Lists (VACD), Membership Billing Rules (VACD), Membership Glider Rental Rules (VACD), Membership Statuses (VACD), Membership status role mapping events (V), Membership status role mappings (VACD), Site configurations (VAC)
