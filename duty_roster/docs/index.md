

[→ Duty Roster AppConfig (apps.py)](apps.md) | [→ Management Commands](management.md) | [→ Views](views.md)

See [models.md](models.md#entity-relationship-diagram) for the database schema diagram.

The **Duty Roster** app manages scheduling and assignments for Duty Officers (DO), Assistant Duty Officers (ADO), and other operational roles. It integrates with members, logsheet, and notification systems to ensure smooth club operations.

- **Audience:** authenticated members (view), rostermeisters/admins (edit)
- **Route:** `/duty_roster/`
- **Nav:** included via the main navbar.

---

## Quick Start

1. Log in as a member or rostermeister.
2. Visit `/duty_roster/calendar/` to view your assignments or the full calendar.
3. Rostermeisters can generate, edit, or publish rosters via the admin or web interface.

---

## Pages & Permissions

- `duty_roster.views.roster_home` (landing page)
- `duty_roster.views.duty_calendar_view` (all members, calendar view)
- `duty_roster.views.calendar_day_detail` (day detail)
- `duty_roster.views.blackout_manage` (members, manage blackout dates)
- `duty_roster.views.propose_roster` (rostermeisters, propose/generate roster)

---

## URL Patterns

- `/duty_roster/` – landing page
- `/duty_roster/calendar/` and `/duty_roster/calendar/<year>/<month>/` – calendar view
- `/duty_roster/calendar/day/<year>/<month>/<day>/` – day detail
- `/duty_roster/blackout/` – manage blackout dates
- `/duty_roster/propose-roster/` – propose/generate roster (rostermeister only)

---

## Core Models

- **DutyAssignment**: one row per operations day, holding the members assigned to each duty role
- **MemberBlackout**: member-submitted unavailable dates
- **DutyPreference**: per-member scheduling preferences
- **DutyRoleDefinition**: defines configurable roles

See [models.md](models.md) for details of the main models.

---

## Implementation Notes

- **Templates:** `duty_roster/templates/duty_roster/` (calendar, blackout, propose)
- **Models:** `duty_roster/models.py` (see database schema in models.md)
- **Admin:** all core models are editable via Django admin
- **Permissions:** only rostermeisters can generate or edit rosters; all can view
- **Roster Generation:** see `duty_roster/roster_generator.py` for logic

---

## Styling

- Uses Bootstrap 5 for layout and forms
- Custom styles in `static/css/baseline.css`
- Calendar uses color coding for roles and assignments

---

## Troubleshooting

- **Assignment not showing:** check member status and blackout dates
- **Permission denied:** only rostermeisters can edit/generate
- **Calendar not updating:** ensure browser cache is cleared after changes

---

## Development Tips

- To add a new assignment: use admin or `/duty_roster/propose-roster/`
- To update blackout dates: use `/duty_roster/blackout/`
- To regenerate a roster: use `/duty_roster/propose-roster/` (rostermeister only)
- Roster logic is in `roster_generator.py` for customization

---

## Changelog

- **2025-10** Initial Duty Roster documentation.
