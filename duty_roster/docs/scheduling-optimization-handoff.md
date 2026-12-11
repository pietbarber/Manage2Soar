# Duty-roster scheduler optimization handoff

## Objective

Improve scheduler quality with a repeatable loop:

1. Run the full-season synthetic evaluation.
2. Evaluate the JSON report and the raw schedules in it.
3. Change one scheduler behavior.
4. Re-run with identical inputs and compare.
5. Verify, log the result, repeat.

## Current state

- The committed synthetic dataset generator and evaluation command provide a
  repeatable full-season test; the latest role-mix results are recorded below.
- The evaluator defaults to OR-Tools, temporarily configures a year-round season,
  and normally rolls the generated data and configuration changes back.
- The OR-Tools objective considers cumulative assignment counts and role mixes,
  preferred days, pairing, and weekend spacing. Solver outcomes remain dependent
  on time limits, parallel search, and the order in which chunks are generated.

## Environment

Work from `/Users/mikeash/m2s`; the Django repo is `Manage2Soar/`. All Django and
pytest commands go through `./m2s-dev.sh`, which resolves the database container IP.

- If the container runtime is down: `container system start`.
- Python dependencies, migrations, and vendored frontend assets are already
  refreshed for the rebased tree. Do not rerun `npm run vendor` unless needed; it
  rewrites tracked `static/vendor/tablesort.min.js`. If it does, restore with
  `git checkout -- static/vendor/tablesort.min.js`.
- Verification scope: duty-roster tests only. Do not run the full suite:

  ```bash
  ./m2s-dev.sh test duty_roster/tests -q
  ```

- Format checks before declaring an iteration done:

  ```bash
  ./m2s-dev.sh shell -m black --check --line-length 88 <changed python files>
  ./m2s-dev.sh shell -m isort --profile black --line-length 88 --check-only <changed python files>
  ```

- Repo rules from `CLAUDE.md`: create a feature branch before making changes, never
  commit to `main`, ask before touching settings/config/security files, and do not
  commit unless explicitly asked. The `origin` push URL is deliberately `ssh://no-go`,
  so do not attempt to push.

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

Run a baseline and keep the report outside the repo:

```bash
./m2s-dev.sh shell manage.py evaluate_duty_scheduling \
  --year 2027 --size medium --seed 20270301 --scheduler ortools \
  --json > /tmp/m2s-baseline.json 2>/tmp/m2s-baseline.err
```

Use a throwaway database for `--keep-data`: it retains the generated dataset,
assignments, and scheduler/season configuration changes. The evaluation flushes
existing synthetic members for its prefix and updates duty assignments on the
scheduled dates; by default the transaction rolls these changes back.

Optional single-month diagnosis without changing global config:

```bash
./m2s-dev.sh shell manage.py test_ortools_vs_legacy --year 2027 --month 3 --json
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
9. Append a row to the log below, then start the next iteration.

## Run log

| Iteration | Change | Seed / size | Fill rate | Fairness variance | Violations | Solve ms | Verdict |
|---|---|---|---|---|---|---|---|
| baseline | none (doc's original) | 20270301 / medium | 328/328 (100%) | 3.3994 | 0 / 0 | 212.68 | baseline |
| legacy (current config) | season forced year-round, 30s/8 workers | 20270301 / medium | 328/328 (100%) | 6.6309 | 0 / 0 | 296 | reference |
| ortools baseline | stock OR-Tools objective | 20270301 / medium | 328/328 (100%) | 11.3451 | 0 / 0 | 30968 | poor |
| 1-4 | fairness target + pairing tuning | 20270301 / medium | 100% | 2.24 | 0 / 0 | 42486 | better, all FEASIBLE at 10s |
| 6 | capped (linear) cumulative fairness + 30s/8 workers | 20270301 / medium | 100% | 1.8958 | 0 / 0 | 10600 | all chunks OPTIMAL |
| 9 | concave fairness indexed by cumulative season level | 20270301 / medium | 100% | 1.5012 | 0 / 0 | 14412 | best; all chunks OPTIMAL |
| 9b | same, rerun (8 workers is nondeterministic) | 20270301 / medium | 100% | 1.5584 | 0 / 0 | 6400 | stable |

### Cross-seed / cross-size validation

The iteration-9 change was re-run on other seeds and sizes to check for overfitting.
Every run filled 100% of slots with 0 blackout and 0 avoidance violations.

| Run | Scheduler | Members | Fairness variance | Solve ms | Notes |
|---|---|---|---|---|---|
| 20270301 / medium | OR-Tools | 70 | 1.5584 | 6400 | reference |
| 1234 / medium | OR-Tools | 70 | 1.3584 | 27698 | seed variation |
| 99 / medium | OR-Tools | 70 | 1.9012 | 8618 | seed variation |
| 99 / medium | legacy | 70 | 9.6458 | 342 | OR-Tools ~5x better |
| 20270301 / large | OR-Tools | 100 | 0.9216 | 14132 | best absolute result |
| 20270301 / small | OR-Tools | 40 | 6.8600 | 3005 | structural; see below |
| 20270301 / small | legacy | 40 | 16.6522 | 241 | OR-Tools ~2.4x better |

The `small` dataset's higher absolute variance is structural, not a regression: its
40 members leave only 11 instructor- and 11 towpilot-rated people to cover 164 pilot
slots (~7.5 each), and 3 dual-role pilots cover both roles (~13-15 days), while the
14 duty-officer-only members split 82 DO slots (~5.9 each). OR-Tools still roughly
halves legacy's variance on the same data. Absolute fairness therefore depends on the
dataset's role mix; compare schedulers on identical data rather than across sizes.

## Key findings

- **Solver budget, not model size, was the main limit.** With the default 10s and 4
  workers every chunk ended `FEASIBLE`, never `OPTIMAL`. The expensive part was the
  fairness `AbsEquality` auxiliaries: disabling fairness solved the same chunk
  `OPTIMAL` in ~1.4s. Switching to cheap linear/boolean fairness encodings plus
  30s and 8 workers made every chunk `OPTIMAL` in a few seconds and improved quality.
- **Cumulative targets matter across chunks.** Each chunk is solved independently and
  persisted before the next, so the fairness term must target the *cumulative season
  level*, not the per-chunk average. A floor/rounded chunk target alone is degenerate
  (with a fixed chunk total, piling extras on a few members costs the same as
  spreading them).
- **Fairness must be concave and indexed by the absolute season level.** Linear L1
  deviation is degenerate: any over/under pair scores the same, so `min(count,target)`
  and two-sided L1 are equivalent and leave members who fell behind stuck behind.
  Rewarding each successive cumulative level slightly less (200, 160, 120, ...) makes
  the most-behind members the most valuable to schedule, which removes the low
  outliers (no member below 3 in the current run).
- **Pairing works best as a modest per-day bonus.** `PAIRING_BONUS_WEIGHT = 40`
  (well below the fairness weight) gives 100% alignment with the rarer partner's
  duties in the medium dataset while the more frequent partner keeps unpaired extras,
  without concentrating load. A cap/weight high enough to dominate fairness caused
  the earlier `013`/`016`/`065` clustering.
- **Residual variance is structural in the synthetic dataset.** The medium dataset
  has 82 instructor + 82 towpilot slots but only ~20 pilot-rated members (six of them
  dual instructor+towpilot), while 24 duty-officer-only members share the 82 DO slots.
  Pilots therefore must average ~8 duty days and DO-only members cap out around 3.4.
  The achievable fairness floor is well above zero; ~1.5 is close to it. To validate
  further, generate a dataset with more pilot-rated members.
- **8 workers is nondeterministic.** Expect ~0.05-0.10 fairness drift between runs of
  the same inputs. For strict A/B, either accept the range or set
  `num_search_workers = 1` (slower).

## Weekend and preference quality follow-up

The scheduler now rewards preferred Saturday/Sunday assignments, models spacing
between worked weekends for all eligible members, and enforces the documented
`allow_weekend_double` setting across roles and chunk boundaries. Recent scheduled
weekends, including dynamic-role assignments, contribute to spacing. The weekend
double setting no longer controls the unrelated adjacent-weekend same-role rule.

The evaluation report includes preferred-day and role-weight metrics, weekend
doubles and violations, adjacent worked weekends, and rest gaps. Season totals
are computed across chunk boundaries. Role-weight scores are the scheduler's
effective objective weights, not a measure of adherence to a requested role mix.

Representative 2027 synthetic evaluations (five two-month chunks; timing varies):

| Size / seed | Fill | Fairness variance | Preferred day | Adjacent weekends | Time |
| --- | ---: | ---: | ---: | ---: | ---: |
| Medium / 20270301 | 100% | 1.64 | 94.7% | 0 | 14s |
| Medium / 99 | 100% | 1.62 | 100% | 0 | 13s |
| Small / 20270301 | 100% | 5.86 | 100% | 0 | 108s |
| Large / 20270301 | 100% | 1.44 | 100% | 0 | 75s |

No blackout, avoidance, or unapproved weekend-double violations were observed.
The large run contained one opted-in weekend double. Some small and large chunks
reached the 30-second limit with feasible rather than proven-optimal solutions.
Interleaved eight-worker search was tested and still produced differing schedules
across repeated runs; the normal parallel search is retained. The existing
infeasibility fallback logs when repeat constraints are relaxed, and the outer
roster generator can still fall back to the legacy scheduler. Full-year results
remain dependent on sequential chunk decisions rather than a season-wide optimum.

## Season role-mix follow-up

The role split objective now uses role counts from earlier chunks. A member whose
previous assignments overrepresented one role can therefore catch up in another;
eligible roles without a currently available slot remain part of the target.
Prior dynamic-role assignments are counted as well as legacy assignments.

The evaluator reports per-member role mix deviation and per-pair co-assignment,
including a separate pairing rate for members with distinct eligible roles. This
compatibility check is only an upper bound: blackouts and other constraints can
still prevent co-assignment. Role-mix deviation is half the sum of absolute
differences between actual and target counts, divided by the total assignments
of members with explicit positive multi-role preferences.

The synthetic generator now prioritizes multi-role members for custom preference
profiles and normalizes skewed percentages to 100. Consequently these datasets
are different from the earlier validation runs, even with the same seed. For the
updated medium datasets, season mix deviation changed from 24.00% to 4.45% on
seed 20270301 and 17.67% to 1.42% on seed 99 when prior role counts were added.
Both comparisons filled all 328 slots with no blackout or avoidance violations;
compatible pairing alignment was 96.43% and 100% in the respective updated runs.
These are samples, not deterministic guarantees. Small and large updated samples
also filled all slots and had 0.04% and 2.38% role-mix deviation, respectively;
the small sample hit the 30-second limit on four chunks.

## Pitfalls

- An aborted pytest run can leave `test_manage2soar` locked. There is no
  `container restart` subcommand here; use
  `container stop m2s-db && container start m2s-db`.
- Do not run the full test suite; duty-roster tests are the agreed verification.
- Do not leave synthetic members or assignments in the dev database.
- Do not commit or push without an explicit request.
