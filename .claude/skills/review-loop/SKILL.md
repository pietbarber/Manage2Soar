---
name: review-loop
description: Iteratively review and fix a PR using the local LLM before commercial code review.
disable-model-invocation: true
---

# Iterative PR Review and Remediation

Review the PR associated with the current branch,
or the PR specified in $ARGUMENTS.

## Constraints

- Maximum 5 review-and-fix rounds.
- Start each review in a fresh subagent context.
- Do not post intermediate GitHub comments.
- Do not push or merge changes.
- Preserve unrelated working-tree changes.
- Do not expand the scope of the PR.
- Invoke the llm-review agent explicitly in LOCAL mode.
- Pass the established comparison base to every reviewer.
- Review the complete current working tree, including
  uncommitted fixes from previous iterations.
- Never invoke the reviewer in STANDALONE mode.
- Do not suppress unresolved findings merely because
  they were reported in an earlier iteration.
  - Continue automatically between review and remediation
  rounds without waiting for user confirmation, subject
  to configured tool permission policies.
- Do not commit changes.
- Run formatting tools only against affected files.
- Keep a running record of iteration numbers, findings,
  fixes, and test results. Preserve this record through
  context compaction.- Continue automatically between review and remediation
  rounds without waiting for user confirmation, subject
  to configured tool permission policies.
- Do not commit changes.
- Run formatting tools only against affected files.
- Keep a running record of iteration numbers, findings,
  fixes, and test results. Preserve this record through
  context compaction.

## Workflow

1. Identify the PR and its base branch using gh.
2. Record the initial working-tree state.
3. Invoke a fresh llm-review subagent in LOCAL mode.
   Pass the PR number, repository, and comparison base.
   Require it to review the complete current working
   tree, including uncommitted remediation and relevant
   untracked files.
   Do not substitute your own review for the subagent.
   If subagent invocation fails, report the failure.
4. Validate every finding against the source.
5. Reject unsupported or speculative findings.
6. Fix confirmed findings with minimal changes.
7. Add regression tests where appropriate.
8. Run relevant tests, isort, and black.
9. Start a fresh review.
10. Repeat until a termination condition is met.

## Termination conditions

- No confirmed actionable findings.
- Maximum iteration count reached.
- Repeated findings without meaningful progress.
- Conflicting fixes or oscillating changes.
- Architectural decisions requiring human input.
- Unrecoverable test failures.

## Final validation

## Final validation

Run the relevant regression tests and inspect
the final diff for unintended changes.

If the last review resulted in code changes, invoke
one final fresh llm-review subagent in LOCAL mode.

This final review does not authorize another round
of fixes if the iteration limit has been reached.

Report any remaining findings. Do not claim the PR
is clean merely because the iteration limit was reached.

Do not request a paid GitHub Copilot review.
Leave all changes uncommitted for human inspection.

## Final report

Report:
- Number of iterations.
- Findings identified and resolved per iteration.
- Rejected findings and reasons.
- Tests executed and results.
- Remaining concerns.
- Whether the PR is ready for independent review.

Never claim that the absence of findings proves
the absence of defects.
