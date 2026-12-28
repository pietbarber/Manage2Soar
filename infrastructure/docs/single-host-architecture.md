# Single-Host Manage2Soar Architecture

## Overview

This document describes the architecture for deploying Manage2Soar as a complete single-host solution. This deployment model is designed for soaring clubs that prefer to self-host rather than participate in the Manage2Soar.com multi-tenant GKE deployment.

**Target Use Case:** A single Ubuntu 22.04+ server running all M2S components for one club.

## Architecture Diagram

```mermaid
flowchart TB
    subgraph Internet["Internet"]
        Users[/"Club Members<br/>(Web Browsers)"/]
        ExtMail["External Email<br/>(Incoming)"]
    end

    subgraph SingleHost["Single Host Ubuntu Server"]
        subgraph WebStack["Web Stack"]
            NGINX["NGINX<br/>─────────<br/>• TLS termination (Let's Encrypt)<br/>• Static file serving<br/>• Reverse proxy to Gunicorn<br/>• Rate limiting"]
            Gunicorn["Gunicorn<br/>─────────<br/>• WSGI server<br/>• Process management<br/>• Worker processes"]
            Django["Django 5.2<br/>─────────<br/>• Manage2Soar Application<br/>• All apps: members, logsheet,<br/>  duty_roster, analytics, etc."]
        end

        subgraph DataLayer["Data Layer"]
            PostgreSQL["PostgreSQL 17<br/>─────────<br/>• Primary database<br/>• All M2S data<br/>• Backups via pg_dump"]
            MediaFiles[("Media Files<br/>─────────<br/>/var/www/m2s/media/<br/>• Uploaded images<br/>• Documents")]
            StaticFiles[("Static Files<br/>─────────<br/>/var/www/m2s/static/<br/>• CSS, JS, Images<br/>• collectstatic output")]
        end

        subgraph MailStack["Mail Stack"]
            Postfix["Postfix<br/>─────────<br/>• MTA (send/receive)<br/>• Virtual aliases<br/>• TLS encryption"]
            OpenDKIM["OpenDKIM<br/>─────────<br/>• DKIM signing<br/>• Key management"]
            Rspamd["Rspamd<br/>─────────<br/>• Spam filtering<br/>• Member whitelist"]
        end

        subgraph Services["System Services"]
            Systemd["Systemd<br/>─────────<br/>• gunicorn.service<br/>• m2s-*.timer<br/>• nginx.service"]
            Cron["M2S Cron Jobs<br/>─────────<br/>• Email reminders<br/>• Data sync<br/>• Maintenance tasks"]
        end
    end

    Users -->|"HTTPS :443"| NGINX
    NGINX -->|"proxy_pass :8000"| Gunicorn
    Gunicorn --> Django
    Django --> PostgreSQL
    Django --> MediaFiles
    NGINX --> StaticFiles
    NGINX --> MediaFiles

    Django -->|"SMTP :587"| Postfix
    ExtMail -->|"SMTP :25"| Postfix
    Postfix --> OpenDKIM
    OpenDKIM --> Rspamd

    Systemd --> Gunicorn
    Systemd --> Cron
```

## Component Details

### 1. NGINX (Reverse Proxy & Static Server)

**Purpose:** TLS termination, static file serving, reverse proxy

**Configuration:**
- Listen on ports 80 (redirect to 443) and 443 (HTTPS)
- TLS certificates via Let's Encrypt (certbot)
- Serve static files directly from `/var/www/m2s/static/`
- Serve media files from `/var/www/m2s/media/`
- Proxy all other requests to Gunicorn on `127.0.0.1:8000`
- Rate limiting for login/API endpoints
- Security headers (HSTS, X-Frame-Options, etc.)

**Key Files:**
```
/etc/nginx/sites-available/m2s.conf
/var/www/m2s/static/
/var/www/m2s/media/
```

### 2. Gunicorn (WSGI Server)

**Purpose:** Run Django application with process management

**Configuration:**
- Bind to `127.0.0.1:8000` (not exposed to internet)
- Worker processes: 3 by default (`m2s_gunicorn_workers`); `(2 * CPU cores) + 1` is the suggested tuning
- Worker class: `sync` (or `gevent` for async)
- Timeout: 120 seconds
- Managed by systemd for auto-restart

**Key Files:**
```
/etc/systemd/system/gunicorn.service
/opt/m2s/gunicorn.conf.py
```

### 3. Django Application

**Purpose:** Core Manage2Soar application

**Configuration:**
- Deployed to `/opt/m2s/app/`
- Python 3.14 virtual environment at `/opt/m2s/venv-python3.14/` by default.
  See the [single-host deployment guide](../../docs/single-host-ansible-deployment.md#djangogunicorn-application)
  for APT prerequisites and upgrading an existing virtualenv.
- Environment variables in `/opt/m2s/app/.env`
- Static files collected to `/var/www/m2s/static/`
- Media files stored in `/var/www/m2s/media/`

**Key Environment Variables:**
```bash
DJANGO_SETTINGS_MODULE=manage2soar.settings_single_host
DJANGO_SECRET_KEY=<generated-secret>
DB_NAME=m2s
DB_USER=m2s
DB_PASSWORD=<password>
DB_HOST=localhost
DB_PORT=5432
ALLOWED_HOSTS=your-domain.com
STATIC_URL=/static/
STATIC_ROOT=/var/www/m2s/static/
MEDIA_URL=/media/
MEDIA_ROOT=/var/www/m2s/media/
EMAIL_HOST=localhost
EMAIL_PORT=587
EMAIL_HOST_USER=m2s-app@your-domain.com
EMAIL_HOST_PASSWORD=<smtp-password>
```

### Settings source of truth

`manage2soar/settings.py` is the default settings module for local development
and GKE. `manage2soar/settings_single_host.py` configures single-host deployments.
Both import shared settings from `manage2soar/settings_common.py`.

For single-host deployments, `manage2soar/settings_single_host.py` in the
application checkout is the authoritative settings module for development and
tests. The m2s-app role renders
`infrastructure/ansible/roles/m2s-app/templates/settings_single_host.py.j2`
over that path on the host, as it always has. The template is therefore a
required second copy and must be updated in the same change as the checked-in
module.

Both variants honor `DJANGO_TIMEZONE` and default to `America/New_York`.
They use the same application order and template context processors.
GKE adds `storages` for Google Cloud Storage. Single-host adds WhiteNoise and
social-auth exception middleware. The explicit `EMAIL_PORT` and
`DEFAULT_FROM_EMAIL` overrides work in both variants. GKE falls back to port
587 and `noreply@manage2soar.com`. Single-host falls back to port 25 and
`noreply@example.com`.

Drift is prevented by:

- `infrastructure/ansible/roles/m2s-app/tests/test_settings_single_host_template.py`,
  which renders the template and fails if its parsed Python body differs from
  `manage2soar/settings_single_host.py`;
- `infrastructure/ansible/roles/m2s-app/tests/test_settings_contract.py`,
  which asserts that the role deploys the template, that the deployment uses
  the single-host settings module, that required environment variables are
  present, and that both variants resolve shared application and security
  settings consistently under synthetic configuration.

Edit shared behavior in `manage2soar/settings_common.py`. Update the checked-in
single-host module and its Ansible template together when changing a single-host
override. Run Django's system and migration checks with both settings modules.

### Known single-host gaps (follow-up)

These are recorded so they are not mistaken for parity. They are deliberately
out of scope for the roles/permissions change:

- `m2s_git_branch` defaults to `main`; single-host is not pinned to a release
  artifact or commit, and the deployed commit is not reported.
- CI does not currently run the settings contract test, the Ansible syntax
  check, or a single-host application smoke test.



### 4. PostgreSQL Database

**Purpose:** Primary data store

**Configuration:**
- PostgreSQL 17 (latest stable)
- Database: `m2s`
- User: `m2s` with strong password
- Listen on `127.0.0.1:5432` (local only)
- Daily pg_dump backups to `/var/backups/postgresql/daily/`

**Key Files:**
```
/etc/postgresql/17/main/postgresql.conf
/etc/postgresql/17/main/pg_hba.conf
/var/backups/postgresql/daily/
```

### 5. Mail Server Stack

**Purpose:** Send and receive club email

**Components:**
- **Postfix:** MTA for sending/receiving email
- **OpenDKIM:** DKIM signing for deliverability
- **Rspamd:** Spam filtering with member whitelist

**Note:** The mail server roles already exist and will be integrated into the single-host playbook.

### 6. Systemd Services

**Services:**
```
gunicorn.service       - Django/Gunicorn application
m2s-*.timer            - One timer per scheduled M2S management command
nginx.service          - Web server (pre-existing)
postgresql.service     - Database (pre-existing)
postfix.service        - Mail server (pre-existing)
```

## Directory Structure

```
/opt/m2s/
├── app/                    # Django application code
│   ├── manage.py
│   ├── manage2soar/
│   ├── members/
│   ├── logsheet/
│   ├── .env                # Environment variables (gitignored)
│   └── ...
├── venv-python3.14/        # Python virtual environment
└── gunicorn.conf.py        # Gunicorn configuration

/var/log/m2s/
├── gunicorn-access.log
├── gunicorn-error.log
├── django.log
└── cron.log

/var/www/m2s/
├── static/                 # Django collectstatic output
│   ├── admin/
│   ├── css/
│   ├── js/
│   └── ...
└── media/                  # User uploads
    ├── member_photos/
    └── documents/

/var/backups/postgresql/
└── daily/                  # Daily PostgreSQL custom-format backups (.pgdump)

/etc/nginx/sites-available/
└── m2s.conf               # NGINX configuration

/etc/systemd/system/
├── gunicorn.service       # Gunicorn service
└── m2s-*.timer            # One timer per scheduled job
```

## Ansible Role Structure

```
infrastructure/ansible/
├── playbooks/
│   ├── mail-server.yml           # Existing mail server playbook
│   └── single-host.yml           # NEW: Complete single-host deployment
│
├── roles/
│   ├── common/                   # Existing: Base system setup
│   ├── postfix/                  # Existing: Postfix MTA
│   ├── opendkim/                 # Existing: DKIM signing
│   ├── rspamd/                   # Existing: Spam filtering
│   ├── m2s-mail-sync/            # Existing: M2S alias sync
│   │
│   ├── postgresql/               # NEW: PostgreSQL database and backups
│   │   ├── defaults/main.yml
│   │   ├── handlers/main.yml
│   │   ├── tasks/
│   │   │   ├── main.yml
│   │   │   ├── backup.yml
│   │   │   └── ...
│   │   └── templates/
│   │       ├── backup.sh.j2
│   │       └── ...
│   │
│   ├── nginx/                    # NEW: NGINX reverse proxy
│   │   ├── defaults/main.yml
│   │   ├── handlers/main.yml
│   │   ├── tasks/main.yml
│   │   └── templates/
│   │       ├── m2s-ssl.conf.j2
│   │       ├── m2s-nossl.conf.j2
│   │       ├── m2s-http.conf.j2
│   │       ├── m2s-public-proxy.conf.j2
│   │       ├── ssl-params.conf.j2
│   │       └── ...
│   │
│   └── m2s-app/                  # NEW: Django/Gunicorn app
│       ├── defaults/main.yml
│       ├── handlers/main.yml
│       ├── tasks/
│       │   ├── main.yml
│       │   └── scheduled_jobs.yml
│       └── templates/
│           ├── env.j2
│           ├── gunicorn.conf.py.j2
│           ├── gunicorn.service.j2
│           └── ...
│
├── group_vars/
│   ├── all.yml.example           # UPDATE: Add new variables
│   └── single_host.yml.example   # NEW: Single-host specific vars
│
└── inventory/
    ├── hosts.yml.example         # UPDATE: Add single_host group
    └── single_host.yml.example   # NEW: Example single-host inventory
```

## Implementation Plan

### Phase 1: Foundation (Roles: common, postgresql)
1. Update `common` role for single-host prerequisites
2. Create `postgresql` role with secure defaults
3. Test database setup on m2s-sa

### Phase 2: Application Layer (Roles: m2s-app, nginx)
4. Create `m2s-app` role for Django/Gunicorn
5. Create `nginx` role for reverse proxy and static serving
6. Test application deployment and static file serving

### Phase 3: Mail Integration (Existing Roles)
7. Integrate existing mail roles into single-host playbook
8. Configure Django to use local mail server
9. Test email sending and receiving

### Phase 4: Operations (Roles: postgresql backups, m2s-app timers)
10. Configure automated backups in the `postgresql` role
11. Configure M2S cron jobs via systemd timers
12. Test backup/restore procedures

### Phase 5: Documentation & Polish
13. Create comprehensive deployment documentation
14. Create example configuration files
15. Security hardening and final testing

## Security Considerations

### Network Security
- Only ports 22 (SSH), 80 (HTTP redirect), 443 (HTTPS), 25 (SMTP), 587 (SMTP submission) exposed
- PostgreSQL, Gunicorn listen only on localhost
- UFW firewall configured by Ansible

### Application Security
- Django SECRET_KEY generated per-deployment
- Database password generated per-deployment
- All credentials in gitignored files
- HTTPS enforced with HSTS
- Security headers configured in NGINX

### Backup Security
- Database backups optionally encrypted with OpenSSL AES-256 (see `infrastructure/ansible/roles/postgresql/docs/backup-encryption.md`)
- Backup files readable only by root
- Retention: 7 days (`postgresql_backup_retention_days`)

## Configuration Files

### Example Variables

See `infrastructure/ansible/group_vars/single_host.vars.yml.example` for the
current variables with example values, and the matching
`single_host.vault.yml.example` for the secrets it expects.

## Testing Checklist

### Pre-deployment
- [ ] SSH access to target server verified
- [ ] DNS A record points to server IP
- [ ] Required ports open in firewall

### Post-deployment
- [ ] HTTPS works with valid certificate
- [ ] Static files load correctly (CSS, JS, images)
- [ ] Django admin accessible
- [ ] User login works
- [ ] Email sending works
- [ ] Email receiving works (if enabled)
- [ ] Database backups running
- [ ] Cron jobs executing
- [ ] Logs rotating properly

## Rollback Procedure

1. Stop services: `systemctl stop gunicorn nginx`
2. Restore database: `pg_restore -d m2s /var/backups/postgresql/daily/m2s_<timestamp>.pgdump`
3. Restore application: `git checkout <previous-tag>` or restore from backup
4. Start services: `systemctl start nginx gunicorn`
5. Verify functionality

## Support & Troubleshooting

### Common Issues

**502 Bad Gateway**
- Check Gunicorn: `systemctl status gunicorn`
- Check logs: `journalctl -u gunicorn -f`

**Static files not loading**
- Run collectstatic: `/opt/m2s/manage.sh collectstatic`
- Check NGINX config: `nginx -t`

**Database connection errors**
- Check PostgreSQL: `systemctl status postgresql`
- Verify the `DB_*` values in `/opt/m2s/app/.env`

**Email not sending**
- Check Postfix: `systemctl status postfix`
- Check logs: `tail -f /var/log/mail.log`

---

*Document Version: 1.0*
*Last Updated: December 2025*
*Issue Reference: #405*
