# Duty Roster Management Commands

This page documents the management commands available in the `duty_roster` app. These commands are run via `python manage.py <command>` and are intended for club administrators, rostermeisters, or site maintainers.

---

## Commands

### 1. `generate_duty_roster`
Prototype command that prints a duty roster for one month, using member preferences and blackout dates.

**Usage:**
```bash
python manage.py generate_duty_roster <year> <month>
```
- `year`: Year for the roster (positional integer, required)
- `month`: Month for the roster (positional integer, required)

The roster proposes the duty roles the club schedules in the site configuration (the same roles the "Propose Roster" page uses). If no role is scheduled, the command says so and prints no roster. A year or month that is not a calendar month is rejected with an error. Nothing is saved.

---

### 2. `import_duty_constraints`
Imports duty preferences, pairings, avoidances and blackout dates from a legacy `membership.json` export (JSON only). Each record is matched to the member with the closest display name (fuzzy match); records with no close match are skipped with a warning.

A preference the import creates takes its preferred day, comment, "don't schedule" flag and last duty date from the record. The comment is the record's `comment`, or its `web-comment` when `comment` is missing, null, empty or otherwise falsy (`false`, `0`, `[]`). The file carries no assignment rate, so the new preference's `max_assignments_per_month` is copied from the site's default (`duty_default_max_assignments_per_month`; 8 if there is no site configuration). A site default of 12 or less is copied as it is, so the member keeps the cap they had without a preference and a site default of `0` stays `0`. A site default above 12 is stored as 12, the highest rate a preference can hold, so in that case the member's cap drops to 12 a month. The copied value is then the member's own saved rate: changing the site default later does not change it.

A preference that already exists is treated as the member's own. The import never changes its "don't schedule" flag (in either direction) or its assignment rate, so an opt-out or an explicit rate of `0` survives. Of preferred day, comment and last duty date it fills only a field that is empty; a value already there is kept. That also means a preferred day or comment the member has cleared on the preference page is filled in again from the file by the next run. When the record's `dont-schedule` value differs from the existing preference's flag, the command prints a warning naming the member and both values, and leaves the flag as it is.

`dont-schedule` may be `true`, `1`, `yes` or `y` for "don't schedule" and `false`, `0`, `no` or `n` for the opposite, in any letter case and with spaces around it. A null, empty, spaces-only or missing entry says nothing. Any other value makes the command skip the whole record with a warning: no preference, pairing, avoidance or blackout is imported for it, nor for any later record in the file that matches the same member. A member who has no preference when the record is reached still has none, and after the file is corrected a rerun creates it with the opt-out applied. A member who already has a preference, including one created by an earlier record in the same file, keeps it unchanged; a corrected opt-out then only produces the warning described above and has to be set by hand.

If the file carries opt-outs, run `import_duty_constraints` before `backfill_duty_preferences`. The backfill creates preferences with the flag off, and the import then treats those as existing and does not apply the file's opt-out to them (it warns instead).

Running the command again with the same file leaves every preference as it is, apart from refilling a field cleared since. Pairings, avoidances and blackouts are added when missing and never duplicated or removed, but the command cannot tell one a member has deleted from one that was never imported, so a rerun creates those again.

The preferred day may be `sat`, `sun`, `saturday` or `sunday`, in any letter case and with spaces around it; it is stored as `sat` or `sun`. A null, empty or spaces-only preferred day says nothing. The last duty date is read as `YYYY-MM-DD` or `MM/DD/YYYY`, and a blackout date as `MM/DD/YYYY`. Any other preferred day, and a last duty date or blackout date that cannot be read, is reported as a warning and left out; the rest of the record is imported.

If two records match the same member (the same name twice, or a near-match landing on a member who has a record of their own), the first record that is not skipped creates the preference if the member has none, and a later one is handled like any existing preference: it can fill fields the first left empty, but cannot change the "don't schedule" flag or anything already set. Pairings, avoidances and blackouts from both records are added. Once one of the records is skipped for its `dont-schedule` value, every later record for that member is skipped too.

The import does not run in a transaction. If it stops part-way, the records before the failure stay imported, and for the record it stopped in the preference and any pairing, avoidance or blackouts already added stay too. A preference is always created complete, with all of its record's values at once, so a failure never leaves one without its "don't schedule" flag.

**Usage:**
```bash
python manage.py import_duty_constraints <membership.json>
```
- `<membership.json>`: Path to the legacy JSON file

---

### 3. `backfill_duty_preferences`
Creates a `DutyPreference` for each active member who has none, splitting duty evenly over the roles the member could set on the preference page: roles the member holds (instructor, duty officer, assistant duty officer, tow pilot, or commercial pilot by glider rating) that the club schedules. One such role gets 100%, two get 50% each, three 33% each, four 25% each and five 20% each; every other role stays at 0%. Which roles the club schedules comes from the site configuration's scheduling flags, or, when dynamic duty roles are enabled and active role definitions exist, from the legacy roles those definitions map to.

Members with no such role get no record and are counted in the output. Existing preferences are never changed, so the command is safe to run again.

A new record's `max_assignments_per_month` is copied from the site's default (`duty_default_max_assignments_per_month`; 8 if there is no site configuration). A site default of 12 or less is copied as it is, so the member keeps the cap they had without a preference and a site default of `0` stays `0`. A site default above 12 is stored as 12, the highest rate a preference can hold, so in that case the member's cap drops to 12 a month. The copied value is then the member's own saved rate: changing the site default later does not change it.

**Usage:**
```bash
python manage.py backfill_duty_preferences
```

---

### 4. `expire_ad_hoc_days`
Runs every 15 minutes and expires tomorrow's unconfirmed ad-hoc duty day during
the club-local 23:00 hour. The assignment is removed only after the cancellation
email is sent successfully, so a failed delivery remains eligible for retry.

**Usage:**
```bash
python manage.py expire_ad_hoc_days
```

---

### 5. `send_duty_preop_emails`
Sends pre-operation reminder emails to members assigned to upcoming duty days.

**Usage:**
```bash
python manage.py send_duty_preop_emails
```
- `--date YYYY-MM-DD`: Target date for the pre-op report (optional)

---

### 6. `send_maintenance_digest`
Sends a summary of all unresolved maintenance issues (grounded aircraft first) to the aircraft meisters of the affected gliders and towplanes. No email is sent when there are no open issues.

**Usage:**
```bash
python manage.py send_maintenance_digest
```

---

### 7. `generate_duty_dataset`

Creates a synthetic roster dataset with member qualifications, preferences,
pairings, avoidances, and blackout dates. Custom duty-percentage profiles favor
multi-role members and use percentages totaling 100.

```bash
python manage.py generate_duty_dataset --size medium --seed 20270301
```

Use the command's `--help` for size, date-range, and cleanup options. Run
synthetic-data commands against a throwaway database.

---

### 8. `evaluate_duty_scheduling`

Generates synthetic data and evaluates a March–December season in two-month
chunks by default. It reports fill, fairness, preferences, role mix, pairing,
weekend spacing, constraint violations, and timing.

```bash
python manage.py evaluate_duty_scheduling --year 2027 --size medium --seed 20270301 --scheduler ortools --json
```

The default transaction rolls back the generated data and temporary scheduler
configuration. `--keep-data` retains both, including season configuration changes
and scheduled assignments, so use it only in a throwaway database. The reported
scheduler flag does not exclude an OR-Tools-to-legacy fallback; inspect logs for
the actual path taken. See the [optimization handoff](scheduling-optimization-handoff.md)
for report definitions, evaluation methodology, and measured results.

---

## Notes
- All commands must be run from an activated virtual environment with Django installed.
- Some commands may require additional arguments or environment variables (see command help with `--help`).
- Output and errors are printed to the console.

---


## Changelog
- **2025-10** Initial management command documentation for duty_roster.

## See Also
- [README (App Overview)](README.md)
- [AppConfig](apps.md)
- [Views](views.md)
- [Scheduling optimization handoff](scheduling-optimization-handoff.md)
