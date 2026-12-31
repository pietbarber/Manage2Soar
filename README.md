
# Manage2Soar

Manage2Soar is a Django 5.2 platform for soaring club operations and member management.
It combines members, duty roster scheduling, flight logging, instruction workflows, analytics,
notifications, and CMS content in one integrated system.

## Highlights

- Google OAuth2 login with Django fallback authentication
- Role-based access for members, instructors, duty officers, and admins
- Flight operations logging and closeout workflows
- Duty roster scheduling and volunteer preference support
- Read-only analytics and reporting dashboards
- TinyMCE-powered rich content management
- PWA/offline support for key flight logging flows

## Project Structure

Major apps:

- `members` - member profiles, roles, badges, qualifications
- `logsheet` - flight logging and operational records
- `duty_roster` - scheduling, swaps, ad-hoc operations workflows
- `instructors` - training records and syllabus/report flows
- `analytics` - read-only metrics and charts
- `cms` - homepage/content management for public and member audiences
- `knowledgetest` - quiz and written test management
- `notifications` - automated and ad-hoc email workflows
- `siteconfig` - club/site configuration

## Local Development

### Prerequisites

- [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.14 (uv can install Python)
- PostgreSQL 17+ (recommended baseline)
- Node.js and npm for vendoring frontend assets
- Git

### Option A: Automated Setup

```bash
git clone https://github.com/pietbarber/Manage2Soar.git
cd Manage2Soar
./infrastructure/scripts/setup-dev.sh
```

The script installs the locked dependencies and pre-commit hooks. Complete steps
3 and 4 in Option B to configure `.env` and create the local PostgreSQL database
and user. Then vendor frontend assets, apply migrations, and start local
development on port 8001:

```bash
npm ci && npm run vendor
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver 127.0.0.1:8001
```

### Option B: Manual Setup

1. Clone and enter the repo:

```bash
git clone https://github.com/pietbarber/Manage2Soar.git
cd Manage2Soar
```

2. Install the locked dependencies and pre-commit hooks:

```bash
uv sync
uv run pre-commit install
npm ci && npm run vendor
```

3. Create a local environment file:

```bash
cp .env.example .env
```

At minimum, set values for:

- `DJANGO_SECRET_KEY`
- `DB_PASSWORD`

The [.env.example](.env.example) file lists settings for both the default and
single-host variants. Optional assignments stay commented so that local setup
uses the settings defaults. When adding a settings environment variable,
document it there and supply a safe fallback or wire it into the applicable
Ansible deployment template.

4. Create the local database and user (example):

```bash
sudo -u postgres psql
```

```sql
CREATE DATABASE manage2soar;
CREATE USER m2s WITH PASSWORD 'your-password-here' CREATEDB;
ALTER ROLE m2s SET client_encoding TO 'utf8';
ALTER ROLE m2s SET default_transaction_isolation TO 'read committed';
ALTER ROLE m2s SET timezone TO 'UTC';
GRANT ALL PRIVILEGES ON DATABASE manage2soar TO m2s;
ALTER DATABASE manage2soar OWNER TO m2s;
\q
```

5. Apply migrations and create an admin user:

```bash
uv run python manage.py migrate
uv run python manage.py createsuperuser
```

6. Run the dev server on port 8001:

```bash
uv run python manage.py runserver 127.0.0.1:8001
```

Open:

- http://127.0.0.1:8001
- http://127.0.0.1:8001/admin

### Option C: GCP Installation via Ansible (IaC)

If you are installing Manage2Soar directly onto Google Cloud infrastructure,
use the Ansible playbooks rather than manual cloud setup.

```bash
cd infrastructure/ansible
cp inventory/gcp_app.yml.example inventory/gcp_app.yml
mkdir -p group_vars/gcp_app
cp group_vars/gcp_app.vars.yml.example group_vars/gcp_app/vars.yml
cp group_vars/gcp_app.vault.yml.example group_vars/gcp_app/vault.yml
ansible-vault encrypt --vault-password-file ~/.ansible_vault_pass group_vars/gcp_app/vault.yml
ansible-playbook -i inventory/gcp_app.yml --vault-password-file ~/.ansible_vault_pass playbooks/gcp-app-deploy.yml
```

Primary instructions:

- [infrastructure/ansible/README.md](infrastructure/ansible/README.md)
- [infrastructure/ansible/docs/gke-deployment-guide.md](infrastructure/ansible/docs/gke-deployment-guide.md)

### Troubleshooting

Database auth errors:

- Ensure `.env` exists and includes `DB_PASSWORD`
- Confirm PostgreSQL is running (`sudo systemctl status postgresql`)

Command not found errors:

- Install uv and run `uv sync --locked`, then prefix development commands with `uv run`.

Port issues:

- Use `127.0.0.1:8001` for local development

## Testing and Quality

See [AGENTS.md](AGENTS.md#command-reference) for the full command table and
[its testing policy](AGENTS.md#which-checks-to-run) for choosing checks. Unit
tests are the default; E2E tests are opt-in and run sequentially.

Run the unit suite:

```bash
uv run pytest
```

Run an individual test or the explicitly requested E2E suite:

```bash
uv run pytest path/to/test.py::TestClass::test_name
uv run pytest e2e_tests/e2e/ -v
```

The E2E suite runs sequentially and is excluded from default pytest collection.
Run the applicable `manage.py check`, migration check, and pre-commit commands
from the canonical command table for configuration or code changes.

## Production Deployment

Manage2Soar is deployed using Infrastructure as Code (IaC) with Ansible.

| Feature | Single-Host | GKE (Kubernetes) |
|---------|-------------|------------------|
| Best for | Small clubs | Larger or multi-tenant deployments |
| Infrastructure | Single VM | Google Kubernetes Engine |
| Database | Local PostgreSQL | Cloud SQL (PostgreSQL) |
| Scaling | Vertical | Horizontal |
| Availability | Basic | High (2+ pods) |

Quick start (single-host):

```bash
cd infrastructure/ansible
cp inventory/single_host.yml.example inventory/single_host.yml
ansible-playbook -i inventory/single_host.yml playbooks/single-host.yml
```

Quick start (GKE):

```bash
cd infrastructure/ansible
cp inventory/gcp_app.yml.example inventory/gcp_app.yml
ansible-playbook -i inventory/gcp_app.yml playbooks/gcp-app-deploy.yml
```

Deployment docs:

- [infrastructure/ansible/README.md](infrastructure/ansible/README.md)
- [infrastructure/ansible/docs/gke-deployment-guide.md](infrastructure/ansible/docs/gke-deployment-guide.md)
- [docs/single-host-ansible-deployment.md](docs/single-host-ansible-deployment.md)

## Documentation

- [Documentation index](docs/README.md) for guides, workflows, runbooks, and reference
- Deployment and diagnostic scripts: [infrastructure/scripts/](infrastructure/scripts/)
- Roadmap and contribution opportunities: [roadmap.md](roadmap.md)

Repository conventions: keep agent instructions and tool configuration at the
root; place operational scripts in `infrastructure/scripts/`, historical
Kubernetes references in `infrastructure/k8s/`, and setup checklists in
`docs/checklists/`. Active GKE manifests remain with the Ansible deployment role.

## Contributing

Contributions are welcome via feature branches and pull requests.

- Do not commit directly to `main`
- Open an issue first for major changes
- Run pre-commit and relevant tests before opening a PR

## Contact

For questions or support, contact [Piet Barber](mailto:pb+GitHub@pietbarber.com).
