# Evaluating duty-roster scheduling

## Objective

Improve scheduler quality with a repeatable loop:

1. Run the full-season synthetic evaluation.
2. Evaluate the JSON report and the raw schedules in it.
3. Change one scheduler behavior.
4. Re-run with identical inputs and compare.
5. Verify, log the result, repeat.

## Current state

- The committed synthetic dataset generator and evaluation command provide a
  repeatable full-season test.
- The evaluator defaults to OR-Tools, temporarily configures a year-round season,
  and normally rolls the generated data and configuration changes back.
- The OR-Tools objective considers cumulative assignment counts and role mixes,
  preferred days, pairing, and weekend spacing. Solver outcomes remain dependent
  on time limits, parallel search, and the order in which chunks are generated.

## The pipeline tool

`evaluate_duty_scheduling` generates a synthetic dataset, then schedules Mar 1 -
Dec 15 in calendar-month-aligned two-month chunks:

- Mar 1 - Apr 30
- May 1 - Jun 30
- Jul 1 - Aug 31
- Sep 1 - Oct 31
- Nov 1 - Dec 15

Assignments are persisted to the database after each chunk, so each subsequent
chunk sees the previous chunk's assignments for anti-repeat and prior-assignment
checks. By default the whole run is rolled back at the end; generated members and
assignments do not persist.

Key options:

| Option | Default | Purpose |
|---|---|---|
| `--year` | 2027 | Season year. |
| `--size` | `medium` | `small` (40), `medium` (70), `large` (100). |
| `--members` | - | Explicit member count; overrides `--size`. |
| `--seed` | `20270301` | Reproducible dataset for a given generator version. Keep fixed for A/B comparisons. |
| `--chunk-months` | `2` | Chunk width in calendar months. |
| `--scheduler` | `ortools` | Select `ortools` or `legacy`; configures the scheduler flag during the run. |
| `--username-prefix` | `dutydemo` | Prefix used to identify generated members. |
| `--roles` | all four | Comma subset of `instructor,duty_officer,assistant_duty_officer,towpilot`. |
| `--json` | off | Write only the JSON report to stdout; progress/logs go to stderr. |
| `--output` | - | Also write the JSON report to a path inside the container. |
| `--keep-data` | off | Retain generated members/assignments for UI inspection. |

In a disposable development database, run a baseline and keep the report outside the repo:

```bash
.venv/bin/python manage.py evaluate_duty_scheduling \
  --year 2027 --size medium --seed 20270301 --scheduler ortools \
  --json > /tmp/m2s-baseline.json 2>/tmp/m2s-baseline.err
```

Use a throwaway database for `--keep-data`: it retains the generated dataset,
assignments, and scheduler/season configuration changes. The evaluation flushes
existing synthetic members for its prefix and updates duty assignments on the
scheduled dates; by default the transaction rolls these changes back.

Optional single-month diagnosis without changing global config:

```bash
.venv/bin/python manage.py compare_ortools_vs_legacy --year 2027 --month 3 --json
```

## Report structure

Top level:

- `year`, `window`, `chunk_months`, `scheduler_flag`, `keep_data`.
- `scheduler_flag` reflects `SiteConfiguration.use_ortools_scheduler`; it does not
  prove which algorithm ran, because `generate_roster()` can fall back to legacy
  after an OR-Tools failure.
- `dataset`: size label, member count, seed, username prefix.
- `summary`: `totals`, `per_role`, `empty_slot_diagnostic_counts`,
  `assignments_per_member`, `pairing`, and `role_mix`.
- `chunks`: one entry per two-month chunk.

Each chunk contains:

- `label`, `start`, `end`, `solve_time_ms`.
- `metrics`: `days`, `total_slots`, `filled_slots`, `unfilled_slots`, `fill_rate`,
  `per_role`, `fairness_variance`, `blackout_violations`,
  `avoidance_violations`, preference and preferred-day scores, weekend doubles,
  adjacent-weekend repeats, rest gaps, `empty_slot_diagnostic_counts`, and
  `assignments_per_member`.
- `schedule`: one entry per scheduled date, with
  `date`, `slots` (`{role: {id, username, name} | null}`), and `diagnostics`
  (`{role: {summary, reasons}}` for unfilled slots).

Metric caveats:

- `fairness_variance` is the population variance of per-member assignment counts,
  computed per chunk and recomputed across all chunks in `summary`. Members with
  zero assignments are excluded, so a lower value means a more even load among
  members who actually served.
- `blackout_violations` and `avoidance_violations` should both stay at zero.
- `summary.pairing` reports aligned days relative to the less-scheduled member's
  days, including a separate rate for pairs with distinct eligible roles. It is
  not a hard-constraint violation count.
- `summary.role_mix` measures deviation from explicit multi-role percentages;
  it is distinct from the per-assignment preference-weight score. A `null` rate
  means no eligible assignments were available to measure.
- Season-level rest and preference metrics are recomputed over all chunks, so
  rest gaps and weekend doubles crossing chunk boundaries are included.

## Evaluation checklist

For each run:

1. Compare `summary.totals.fill_rate` and `summary.per_role` to the baseline. Watch
   for roles that are chronically unfilled.
2. Require zero `blackout_violations` and zero `avoidance_violations`.
3. Compare `summary.totals.fairness_variance`; lower is better, but not at the cost
   of fill rate or constraint compliance.
4. Compare `summary.pairing`, `summary.role_mix`, preferred-day matching, and
   weekend/rest metrics; check `summary.totals.solve_time_ms` for regressions.
5. Read `chunks[].schedule` directly:
   - Same member on consecutive weekends or over-used in one chunk.
   - Same avoidance/pairing pairs repeatedly co-scheduled or separated.
   - Specific dates or roles that consistently fail.
   - Whether custom `max_assignments`, duty percentages, preferred days, and
     weekend-double preferences appear to be honored.
6. Read `chunks[].metrics.empty_slot_diagnostic_counts` for the dominant failure
   reasons when slots are unfilled.
7. Re-run the winning change with different seeds (for example `1234`, `99`) and
   at least one other size (`small`, `large`) to avoid overfitting one dataset.

Keep the year, size, seed, roles, and chunk width fixed when comparing a single
change. Change one thing per iteration.

## Where to make changes

- `duty_roster/roster_generator.py` - legacy weighted-random selection,
  eligibility, caps, diagnostics.
- `duty_roster/roster_generator.py` - `generate_roster()`, scheduler routing
  and OR-Tools-to-legacy fallback.
- `duty_roster/ortools_scheduler.py` - CP-SAT model, constraints, objective,
  scheduling data extraction, and OR-Tools entry point; strict solve,
  relaxed repeat-constraint retry, and failure path.
- `duty_roster/utils/role_resolution.py`, `duty_roster/utils/roles.py` - dynamic
  role eligibility.
- `duty_roster/models.py` - `DutyPreference`, `DutyAvoidance`, `DutyPairing`,
  `MemberBlackout`, `DutyAssignment`.
- `duty_roster/operational_calendar.py` - season boundaries.
- `duty_roster/management/commands/generate_duty_dataset.py` - dataset shape.
  If you add new constraint coverage here, keep the pipeline defaults in sync.

## Iteration procedure

1. Check `git status --short` and use an appropriate feature branch before editing.
2. Run the baseline command above and save `/tmp/m2s-baseline.json`.
3. From the report, write a one-sentence hypothesis and a measurable success
   criterion (for example, "towpilot fill rate improves on seed 20270301 without
   raising fairness variance or violating blackouts").
4. Make one focused scheduler change.
5. Re-run with the identical command, saving `/tmp/m2s-iteration-N.json`.
6. Compare totals, per-role fill, violations, solve time, and raw schedules.
7. Repeat with at least one other seed; discard the change if it only helps one run.
8. Run duty-roster tests plus black/isort checks.
9. Keep run logs local and summarize relevant results in the pull request.
