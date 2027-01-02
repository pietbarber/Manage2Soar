# Duty Roster Views

This document describes the main view functions in `duty_roster/views.py` and their purposes.

---

## Main Views

- **roster_home(request)**: Public landing page ("Fill a Roster Hole"). Lists open
  duty-role slots (tow pilot, instructor, duty officer, assistant DO, commercial pilot)
  on scheduled days in the current + next calendar month that the requesting member is
  qualified to fill (Issue #1120). Reuses `_build_volunteer_opportunities` from
  `views_swap`. Anonymous users and members with no matches see an inviting empty state;
  the page intentionally stays public so it can serve as the app index (see `test_smoke.py`).
  **Note (Issue #1129):** the commercial-pilot hole is only offered on clubs that BOTH
  enable commercial rides (`commercial_rides_enabled`) AND schedule commercial pilots
  (`schedule_commercial_pilots`); the other four roles keep the #1120 un-gated behavior.
- **blackout_manage(request)**: Allows members to manage their blackout (unavailable) dates.
- **duty_calendar_view(request, year=None, month=None)**: Renders the main duty calendar for a given month/year.
- **calendar_day_detail(request, year, month, day)**: Shows details for a specific day, including assignments and signups.
- **ops_intent_toggle(request, year, month, day)**: Toggles a member's intent to operate on a given day.
- **ops_intent_form(request, year, month, day)**: Displays the form for submitting operational intent.
- **assignment_edit_form(request, year, month, day)**: Form to edit a duty assignment for a specific day.
- **assignment_save_form(request, year, month, day)**: Saves changes to a duty assignment.
- **calendar_ad_hoc_start/confirm(request, year, month, day)**: Handles ad-hoc (non-scheduled) ops day creation and confirmation.
- **calendar_tow_signup/dutyofficer_signup/instructor_signup/ado_signup(request, year, month, day)**: Signup views for various roles on a given day.
- **calendar_cancel_ops_day(request, year, month, day)**: Cancels an ops day and notifies members.
- **calendar_cancel_ops_modal(request, year, month, day)**: Modal dialog for confirming ops day cancellation.
- **propose_roster(request)**: Rostermeister-only view to propose/generate a new roster. Publishing updates the days that stay in the roster in place, so instruction requests on them are kept, and deletes the days in the draft's date range that the draft leaves out. If members have active instruction requests or confirmed glider reservations on a day that would be deleted, the view publishes nothing and asks for confirmation first; on confirmation those bookings are cancelled and each member is notified by e-mail and in the app (`duty_roster/roster_publish.py`). A glider reservation dated before today (the current date in Django's `TIME_ZONE` setting) is the exception: deleting its day leaves it unchanged, so it stays `confirmed` and keeps counting towards the member's reservation limit for the year or quarter (whichever the club uses) and for the month it is dated in, and it is neither listed for confirmation nor reported as cancelled. Instead, after publishing, one message names each removed past day that still has confirmed reservations and says how many were kept and still count towards the members' limits; it is an info message unless the publisher had confirmed cancelling some of them (see below). Whether a day is past is decided once per publish request, so midnight passing during the request changes nothing; if it passes between the confirmation page and the confirming request, a reservation that was listed as to be cancelled is kept, and the message for that day is a warning instead, which also says how many of those kept reservations the publisher had confirmed cancelling before the day ended (this is also logged). Instruction requests on a past day are still deleted with it and still listed for confirmation, but nobody is notified about a past day. The confirmation covers the bookings that were listed: if another is made on one of those days before the publisher confirms, the view asks again. A day that stays in the roster becomes a scheduled, confirmed day even if it was created as an ad-hoc day. On any day that stays in the roster, requests that name an instructor who is not on the day after the publish are detached from them: accepted ones go back to pending and their students are notified, as are, once, students with pending requests on a day left with no instructor. After publishing, one message says how many students were told, and on every publish a warning names each upcoming day in the range that has unanswered instruction requests and no instructor. When publishing empties a day's surge instructor or surge tow pilot slot, the matching `surge_notified` / `tow_surge_notified` flag is cleared, so the automatic surge notice is no longer suppressed for that day; publishing does not itself send it. A publish or remove-dates request with no draft in the session is refused, since publishing would otherwise remove every day in the range. If publishing fails with an unexpected error, nothing is changed and the page is shown again with the same draft, so that it can be published again; it is not regenerated.

## Helper Functions

- **generate_calendar(year, month)**: Helper to build the calendar data structure (nested inside `blackout_manage`).
- **get_adjacent_months(year, month)**: Returns previous/next month for navigation.
- **maybe_notify_surge_instructor/towpilot(day_date)**: Notifies surge instructors/towpilots if needed.
- **is_rostermeister(user)**: Checks if a user has rostermeister privileges.

---

## Notes
- All views use Django's request/response system and are decorated for permissions as needed.
- Calendar and assignment views are central to member and rostermeister workflows.
- For more details, see the function docstrings and inline comments in `views.py`.

---

## See Also
- [README (App Overview)](README.md)
- [Management Commands](management.md)
- [AppConfig](apps.md)
