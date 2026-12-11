# Duty Roster Management Commands

This page documents the management commands available in the `duty_roster` app. These commands are run via `python manage.py <command>` and are intended for club administrators, rostermeisters, or site maintainers.

---

## Commands

### 1. `generate_duty_roster`
Generates a new duty roster for a specified date range, using member preferences and blackout dates.

**Usage:**
```bash
python manage.py generate_duty_roster --start YYYY-MM-DD --end YYYY-MM-DD
```
- `--start`: Start date for the roster (required)
- `--end`: End date for the roster (required)

---

### 2. `import_duty_constraints`
Imports duty constraints (e.g., blackout dates, preferences) from a CSV or JSON file.

**Usage:**
```bash
python manage.py import_duty_constraints <file.csv>
```
- `<file.csv>`: Path to the constraints file

---

### 3. `backfill_duty_preferences`
Backfills or updates member duty preferences based on historical assignments or other logic.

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

---

### 6. `send_maintenance_digest`
Sends a digest email summarizing recent or upcoming maintenance issues to relevant members.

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
