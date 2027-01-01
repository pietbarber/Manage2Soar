# Single-Host Ansible Deployment

For the complete variable-by-variable reference, including the generated
`.env` contract and production safety checks, see the [Deployment Configuration
Reference](deployment-configuration-reference.md).

## Overview

Manage2Soar supports deployment to a single Linux server using Ansible automation. This deployment option is ideal for soaring clubs that want to self-host their instance without the complexity of Kubernetes or cloud infrastructure.

**Key Features:**
- 🚀 **One-Command Deployment**: Complete stack installed with a single `ansible-playbook` command
- 🔒 **Security Hardened**: Fail2ban, rate limiting, secure headers, and encrypted secrets
- 📦 **All-in-One Server**: PostgreSQL, NGINX, Gunicorn, and Django on a single host
- 🔄 **Automated Updates**: Easy re-deployment with migration handling
- 💾 **Automated Backups**: Daily PostgreSQL backups with retention policy

## ✅ Status

| Component | Status | Notes |
|-----------|--------|-------|
| PostgreSQL Role | ✅ **READY** | PostgreSQL 17 with automated backups |
| NGINX Role | ✅ **READY** | Reverse proxy with optional Let's Encrypt SSL |
| Django/Gunicorn Role | ✅ **READY** | WhiteNoise static files, systemd service |
| Main Playbook | ✅ **READY** | Orchestrates all roles |
| Documentation | ✅ **COMPLETE** | README and example files |

## Architecture

### System Overview

```mermaid
graph TB
    subgraph "Internet"
        User[👤 Club Members]
        Admin[👤 Administrators]
    end

    subgraph "Single Host Server"
        subgraph "Web Layer"
            NGINX[NGINX Reverse Proxy<br/>:80 / :443]
        end

        subgraph "Application Layer"
            Gunicorn[Gunicorn WSGI<br/>:8000]
            Django[Django Application]
            WhiteNoise[WhiteNoise<br/>Static Files]
        end

        subgraph "Data Layer"
            PostgreSQL[(PostgreSQL 17<br/>:5432)]
            Media[/Media Files<br/>/var/www/m2s/media/]
            Backups[/Daily Backups<br/>/var/backups/postgresql/]
        end
    end

    User --> NGINX
    Admin --> NGINX
    NGINX --> Gunicorn
    Gunicorn --> Django
    Django --> WhiteNoise
    Django --> PostgreSQL
    Django --> Media
    PostgreSQL --> Backups
```

### Request Flow

```mermaid
sequenceDiagram
    participant U as User Browser
    participant N as NGINX
    participant G as Gunicorn
    participant D as Django
    participant P as PostgreSQL

    U->>N: HTTPS Request

    alt Static File Request
        N->>U: Serve static file directly
    else Dynamic Request
        N->>G: Proxy to upstream
        G->>D: WSGI Request
        D->>P: Database Query
        P->>D: Query Results
        D->>G: HTTP Response
        G->>N: Response
        N->>U: HTTPS Response
    end
```

### Deployment Process

```mermaid
flowchart LR
    subgraph "Control Machine"
        Ansible[Ansible Controller]
        Vault[🔐 Vault Secrets]
        Vars[📋 Variables]
    end

    subgraph "Target Server"
        subgraph "Phase 1: Database"
            PG[PostgreSQL 17]
            DB[(manage2soar DB)]
        end

        subgraph "Phase 2: Web Server"
            NGX[NGINX]
            SSL[SSL Certs]
        end

        subgraph "Phase 3: Application"
            Git[Git Clone]
            Venv[Python venv]
            Migrate[Migrations]
            Static[Collectstatic]
            GUN[Gunicorn Service]
        end
    end

    Ansible --> Vault
    Ansible --> Vars
    Ansible -->|"Role: postgresql"| PG
    PG --> DB
    Ansible -->|"Role: nginx"| NGX
    NGX --> SSL
    Ansible -->|"Role: m2s-app"| Git
    Git --> Venv
    Venv --> Migrate
    Migrate --> Static
    Static --> GUN
```

## Component Details

### PostgreSQL 17

The database role installs and configures PostgreSQL 17 from the official PostgreSQL APT repository.

```mermaid
graph TB
    subgraph "PostgreSQL Role Tasks"
        A[Add APT Repository] --> B[Install PostgreSQL 17]
        B --> C[Configure pg_hba.conf]
        C --> D[Create Database User]
        D --> E[Create Database]
        E --> F[Configure Performance]
        F --> G[Setup Backup Cron]
        G --> H[Configure Logrotate]
    end
```

**Features:**
- Latest PostgreSQL 17 from official repo
- SCRAM-SHA-256 password authentication for local connections
- Automated daily backups to `/var/backups/postgresql/`
- 7-day backup retention policy
- Performance tuning via `postgresql.conf`

### NGINX Reverse Proxy

The web server role configures NGINX as a secure reverse proxy.

```mermaid
graph TB
    subgraph "NGINX Configuration"
        A[Install NGINX] --> B{SSL Enabled?}
        B -->|Yes| C[Install Certbot]
        C --> D[Request Certificates]
        D --> E[Configure HTTPS]
        B -->|No| F[Configure HTTP Only]
        E --> G[Security Headers]
        F --> G
        G --> H[Rate Limiting]
        H --> I[Gzip Compression]
        I --> J[Upstream Configuration]
    end
```

**Security Features:**
- Rate limiting: 10 requests/second burst 20
- Security headers: X-Frame-Options, X-Content-Type-Options, X-XSS-Protection
- Optional Let's Encrypt SSL with automatic renewal
- Connection limits per IP
- Fail2ban integration

### Django/Gunicorn Application

The application role deploys Django with Gunicorn as the WSGI server.

Before deploying, configure the host's APT repositories to provide
`python3.14`, `python3.14-venv`, and `python3.14-dev`. The application role
installs those packages from the configured repositories and installs the
generated `requirements.txt` with pip. Ansible can continue to use the system
`/usr/bin/python3` for its own modules.

On an existing installation, check `group_vars/single_host/vars.yml` and any
inventory, host variables, or extra variables passed to the playbook. Remove
old `m2s_python_version: python3.12` and `m2s_venv_path` overrides to adopt the
defaults, or set them to `python3.14` and a new virtualenv path. The default is
`/opt/m2s/venv-python3.14`. Leave the old `/opt/m2s/venv` in place during the
upgrade. The role checks the selected virtualenv's interpreter before running
pip and reuses a matching environment on redeploy.

After deployment, verify that `/opt/m2s/venv-python3.14/bin/python --version`
reports Python 3.14 and `/opt/m2s/manage.sh check` passes. Use
`systemctl cat gunicorn m2s-clearsessions.service m2s-cleanup-login-attempts.service`
to check the virtualenv used by Gunicorn and the scheduled jobs, substituting
your configured path or an enabled job if needed.

```mermaid
graph TB
    subgraph "Application Deployment"
        A[Create m2s User] --> B[Clone Git Repository]
        B --> C[Create Python venv]
        C --> D[Install Dependencies]
        D --> E[Install Gunicorn + WhiteNoise]
        E --> F[Generate .env File]
        F --> G[Run Migrations]
        G --> H[Collect Static Files]
        H --> I[Configure Systemd Service]
        I --> J[Start Gunicorn]
    end
```

**Features:**
- Git-based deployment from specified branch
- Isolated Python virtual environment
- WhiteNoise for static file serving
- Systemd service with automatic restart
- Environment-based configuration
- Logrotate for log management

## Deployment Workflow

### Prerequisites

```mermaid
graph LR
    A[Target Server<br/>Ubuntu 22.04/24.04] --> B[SSH Access<br/>Key-based auth]
    B --> C[Ansible 2.10+<br/>on control machine]
    C --> D[Domain Name<br/>pointing to server]
```

### Initial Setup Steps

```mermaid
flowchart TB
    subgraph "Step 1: Prepare"
        A[Clone Repository] --> B[Copy Inventory Template]
        B --> C[Edit inventory/single_host.yml]
    end

    subgraph "Step 2: Configure"
        D[Create group_vars/single_host/] --> E[Copy vars.yml.example]
        E --> F[Customize Club Settings]
    end

    subgraph "Step 3: Secrets"
        G[Generate Vault Password] --> H[Create vault.yml]
        H --> I[Add Secrets<br/>DB password, Django key]
    end

    subgraph "Step 4: Deploy"
        J[Test Connection] --> K[Run Playbook]
        K --> L[Verify Deployment]
    end

    C --> D
    F --> G
    I --> J
```

## Security Architecture

```mermaid
graph TB
    subgraph "Network Security"
        FW[UFW Firewall<br/>Ports: 22, 80, 443]
        F2B[Fail2ban<br/>Brute-force protection]
        RL[NGINX Rate Limiting<br/>10 req/s]
    end

    subgraph "Application Security"
        VAULT[Ansible Vault<br/>Encrypted secrets]
        ENV[Environment Variables<br/>Not in code]
        CSRF[Django CSRF<br/>Protection]
    end

    subgraph "Data Security"
        SSL[TLS 1.2+<br/>Let's Encrypt]
        BACKUP[Daily Backups<br/>7-day retention]
        PERMS[File Permissions<br/>Least privilege]
    end

    FW --> F2B
    F2B --> RL
    VAULT --> ENV
    ENV --> CSRF
    SSL --> BACKUP
    BACKUP --> PERMS
```

## Comparison: Single-Host vs Kubernetes

| Feature | Single-Host | Kubernetes (GKE) |
|---------|-------------|------------------|
| **Complexity** | Low | High |
| **Cost** | ~$10-40/month VPS | $70+/month GKE |
| **Scaling** | Vertical only | Horizontal + Vertical |
| **High Availability** | No | Yes (multi-pod) |
| **Maintenance** | Self-managed | Managed infrastructure |
| **Best For** | Small-medium clubs | Large clubs, multiple tenants |
| **Storage** | Local filesystem | Google Cloud Storage |
| **SSL** | Let's Encrypt | GCP Managed Certs |
| **Deployment** | Ansible | Ansible (`gcp-app-deploy.yml`) |

## File Locations

### Application Files

```
/opt/m2s/
├── app/                    # Django application code
│   └── .env                # Environment configuration
├── venv-python3.14/        # Python virtual environment
├── manage.sh               # manage.py wrapper script
└── gunicorn.conf.py       # Gunicorn configuration
```

### Web Server Files

```
/etc/nginx/
├── nginx.conf              # Main NGINX config
├── sites-available/
│   └── m2s.conf           # M2S site configuration
└── sites-enabled/
    └── m2s.conf           # Symlink to sites-available
```

### Data & Logs

```
/var/www/m2s/
├── media/                  # User uploads
└── static/                 # Collected static files (optional)

/var/log/
├── m2s/
│   ├── django.log         # Application logs
│   ├── gunicorn-access.log
│   ├── gunicorn-error.log
│   └── cron.log           # Scheduled job output
└── nginx/
    ├── m2s_access.log
    └── m2s_error.log
```

### Backups

```
/var/backups/postgresql/
└── DB_NAME_YYYY-MM-DD_HHMMSS.pgdump   # Daily PostgreSQL custom-format backups (pg_dump -Fc)
```

## Operational Commands

### Service Management

```bash
# Check all services
sudo systemctl status postgresql nginx gunicorn

# Restart application (after code changes)
sudo systemctl restart gunicorn

# View Django and Gunicorn logs
sudo tail -f /var/log/m2s/gunicorn-error.log /var/log/m2s/django.log

# View NGINX logs
tail -f /var/log/nginx/m2s_access.log
```

### Scheduled Django Jobs

The `m2s-app` role installs and enables ten scheduled-job `m2s-*.timer` systemd timers,
matching the active GKE CronJobs: session cleanup, aging logsheet alerts,
club obligation reminders, finalization-email and stats-dump outbox processors, pre-operation and
instructor emails, ad-hoc day expiration, late SPR alerts, and the monthly
duty delinquent report. They run as the app user with the same `.env` as
Gunicorn. Schedules use UTC regardless of the host timezone, and missed runs
are caught up once when the host comes back online. The configured jobs and
timeouts are in `infrastructure/ansible/roles/m2s-app/defaults/main.yml`.
On redeployment, timers removed from that list are stopped and disabled; the
separately managed django-axes cleanup timer is unaffected. Stats dump files
remain on the media filesystem but direct `/media/exports/stats_dumps/` access
is blocked by NGINX; downloads continue through the authenticated Django view.

```bash
sudo systemctl list-timers 'm2s-*.timer'
sudo systemctl status m2s-process-stats-dump-outbox.timer
sudo tail -f /var/log/m2s/cron.log
```

Jobs log stdout and stderr to `{{ m2s_log_dir }}/cron.log` (normally
`/var/log/m2s/cron.log`), owned by the application user with mode `0640`.
The application logrotate policy rotates this file daily and keeps 14 rotations.
Log redirection runs inside a root-owned wrapper after systemd applies the
application user, so an app-controlled symlink cannot make systemd append as root.
Systemd service status remains available through `systemctl status`.

Override these variables in your single-host inventory to disable all scheduled
Django jobs or individual jobs:

```yaml
m2s_cronjobs_enabled: true
m2s_disabled_scheduled_jobs:
  - notify-aging-logsheets
```

The names match `name` entries in `m2s_scheduled_jobs`. Redeploy with the
`scheduled_jobs` tag to stop and disable excluded timers. The separate
`m2s_stats_dump_outbox_enabled` safety switch still takes precedence, and the
separately managed django-axes cleanup timer is unaffected by these controls.
To change a schedule for one inventory, override `m2s_scheduled_jobs`.
The [shared schedule catalog](../infrastructure/ansible/scheduled-jobs.yml)
defines the UTC defaults for both Ansible targets and the standalone manifest.

`cleanup_old_notifications` and `cleanup_applications_cronjob` remain unscheduled.
PostgreSQL backup cron and systemd-tmpfiles cleanup are separate from these timers.

Before closing issue #437, validate on the test VM: deploy twice and confirm the
second run does not change scheduled-job resources, inspect `systemctl list-timers
'm2s-*.timer'`, check the log ownership and output, and disable/re-enable a job to
verify reconciliation. Check distributed locking using the procedure in
[the cronjob architecture guide](cronjob-architecture.md). These deployment
checks cannot be established by template tests alone.

### Database Operations

```bash
# Django shell
sudo -u m2s /opt/m2s/manage.sh shell

# Create superuser
sudo -u m2s /opt/m2s/manage.sh createsuperuser

# Manual backup
pg_dump -U m2s m2s | gzip > backup.sql.gz
```

### Updates

```bash
# Re-run playbook to update
ansible-playbook -i inventory/single_host.yml \
  --vault-password-file ~/.ansible_vault_pass \
  -e "@group_vars/single_host/vault.yml" \
  -e "@group_vars/single_host/vars.yml" \
  -e "m2s_force_migrate=true" \
  playbooks/single-host.yml
```

## Related Documentation

- **Setup Guide**: [infrastructure/ansible/README.md](../infrastructure/ansible/README.md)
- **Multi-Tenant Deployment**: [multi-tenant-deployment.md](multi-tenant-deployment.md)
- **CronJob Architecture**: [cronjob-architecture.md](cronjob-architecture.md)
- **Notifications System**: [notifications.md](notifications.md)

## GitHub Issue

This deployment option was implemented as part of [Issue #405](https://github.com/pietbarber/Manage2Soar/issues/405).

## Future Enhancements

See [Issue #435](https://github.com/pietbarber/Manage2Soar/issues/435) for planned mail server integration (Postfix + OpenDKIM).
