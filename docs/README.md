# Manage2Soar documentation

## Active guides

- [Contributing and setting up a development checkout](../CONTRIBUTING.md)
- [Testing Django management commands](testing-management-commands.md)
- [Deploying to GKE](../infrastructure/ansible/docs/gke-deployment-guide.md)
- [Deploying to a single host with Ansible](single-host-ansible-deployment.md)
- [Setting up an administrator workstation](admin-workstation-setup.md) and [preparing a production workstation](checklists/production-setup.md)
- [Using the offline logsheet](offline-logsheet.md)
- [Swapping duty assignments](duty-swap-user-guide.md)
- [Managing written-test questions](knowledge-test-question-management-guide.md)

## Workflows

The [workflow index](workflows/README.md) covers membership, instruction, flight
operations, duty scheduling, maintenance, payments, and security. Start with
the [system overview](workflows/01-system-overview.md) to see how the apps fit
together.

## Runbooks

- [Operational runbooks](runbooks/README.md) for deployments, troubleshooting, backups, and tenant imports
- [Roles and permissions release](runbooks/roles-permissions-release.md) for rollout and validation
- [OR-Tools rollback procedure](ortools-rollback-procedure.md) for reverting the duty scheduler

## Reference

- [Deployment configuration](deployment-configuration-reference.md)
- [Multi-tenant deployment architecture](multi-tenant-deployment.md)
- [Cron job architecture](cronjob-architecture.md)
- [Roles and permissions design](roles-and-permissions-design-implementation.md)
- [Duty roster management commands](../duty_roster/docs/management.md) and [scheduling evaluation](../duty_roster/docs/scheduling-evaluation.md)

Individual Django apps also keep technical references in their own `docs/`
directories.

## Retired documentation

Git history preserves retired pages. From the repository root, run
`git log --all -- <former-path>` to find the removal commit, then
`git show <removal-commit>^:<former-path>` to read the preceding version.
See the [contributor documentation policy](../CONTRIBUTING.md#documentation)
for where to keep issue summaries and other task artifacts.
