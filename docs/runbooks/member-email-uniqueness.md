# Member email uniqueness rollout (#1103)

Each nonblank email address belongs to one account within a tenant, including
inactive/historical members, staff, and superusers. The same address can be used
in separate tenants. Comparison ignores case and surrounding Unicode whitespace, including spaces,
tabs, and line endings. Multiple blank addresses are permitted. New account writes store trimmed addresses using the database’s lowercase conversion; the database also guards raw and concurrent writes.

Before deploying migration `members.0060`, run this read-only audit against
**every tenant database**, using that tenant's environment and credentials:

```bash
.venv/bin/python manage.py audit_member_emails
```

For another configured tenant database alias, use `--database <alias>`. The
command defaults to `default`; it does not discover or connect to other tenants
automatically. Do not audit a legacy import source as if it were a tenant.

Legacy `import_members_only --dry-run` and live imports also preflight the full
source batch against tenant accounts and against itself. Conflicts report source
handles before any account is written. Resolve these before retrying the import.

The report lists conflicting addresses, account IDs, usernames, original email
values, active status, and superuser status. Blank accounts are listed separately
and are permitted. Conflicts cause a nonzero exit status. Treat the report as
member data and share it only with the staff handling reconciliation.

Staff must review every conflict. Two accounts for the same person and two
people sharing an inbox need different handling. Obtain distinct addresses or
follow the club's existing account reconciliation procedure. Do not automatically
merge accounts, delete records, or invent replacement addresses. Keep a record
of each tenant's audit and resolution.

After all conflicts have been resolved, repeat the audit immediately before
migration. Quiesce account-creation and email-editing writes during rollout so
old application instances do not encounter the new constraint. Apply migrations
using the existing GKE deployment workflow, or the explicit single-host variant:

```bash
.venv/bin/python manage.py audit_member_emails
.venv/bin/python manage.py migrate
```

Migration `0060` repeats the conflict check and stops with account details if
conflicts remain. It does not send email or change account data. Ask staff to
resolve the listed accounts, then rerun audit and migration. The database
constraint is installed only if the preflight succeeds; a concurrent duplicate
write can also make constraint creation fail, requiring another audit.

Verify migration completion for **every tenant**, then deploy/resume account
writes and smoke-check account creation, email confirmation, and password reset.
A pending email change does not reserve an address: availability is checked
again on confirmation. Ambiguous password recovery sends no links, returns the
usual public response, and logs account IDs for staff investigation.

Rolling back `0060` removes the constraint and leaves account data intact.
Roll back application code too if shared-address behavior must be restored.
