# Manage2Soar Ansible Deployment

This directory contains Ansible playbooks and roles for deploying Manage2Soar. Three deployment options are available:

Run playbooks from this directory so Ansible loads `ansible.cfg`, including
readable YAML task results with multiline deployment summaries and DNS records.
When running from another directory, set `ANSIBLE_CONFIG` to the absolute path
of this directory's `ansible.cfg`.

| Deployment Type | Best For | Cost | Complexity |
|----------------|----------|------|------------|
| **[Single-Host](#single-host-deployment)** | Small-medium clubs, self-hosted | ~$12-24/month VPS | Low |
| **[GKE (Kubernetes)](docs/gke-deployment-guide.md)** | Large clubs, multi-tenant, high availability | ~$70-150/month | Medium |
| **[GKE Cluster Provisioning](docs/gke-cluster-provisioning-guide.md)** | Create new GKE clusters | See cluster costs | Low |

## Complete GKE Workflow

For GKE deployments, use these playbooks in order:

```bash
# Step 1: Provision GKE cluster (one-time)
ansible-playbook -i inventory/gcp_cluster.yml \
  playbooks/gcp-cluster-provision.yml

# Step 2: Deploy application to cluster
ansible-playbook -i inventory/gcp_app.yml \
  --vault-password-file ~/.ansible_vault_pass \
  playbooks/gcp-app-deploy.yml
```

---

# Single-Host Deployment

This section covers deploying a complete Manage2Soar instance on a single server. This is ideal for small to medium-sized soaring clubs that want a self-hosted solution.

## Architecture Overview

```mermaid
graph TB
    subgraph "Single Host Server"
        nginx["NGINX<br/>Port 80/443"]
        gunicorn["Gunicorn<br/>Port 8000"]
        postgresql["PostgreSQL<br/>Port 5432"]
        static["Static Files"]
        django["Django App"]
        dbdata["Database Data"]

        nginx -->|Reverse Proxy| gunicorn
        gunicorn -->|SQL Queries| postgresql
        nginx -.->|Serves| static
        gunicorn -.->|Runtime| django
        postgresql -.->|Storage| dbdata
    end

    client[Client Browser] -->|HTTP/HTTPS| nginx

    style nginx fill:#2196F3,stroke:#1976D2,color:#fff
    style gunicorn fill:#4CAF50,stroke:#388E3C,color:#fff
    style postgresql fill:#FF9800,stroke:#F57C00,color:#fff
    style static fill:#9E9E9E,stroke:#616161,color:#fff
    style django fill:#9C27B0,stroke:#7B1FA2,color:#fff
    style dbdata fill:#795548,stroke:#5D4037,color:#fff
```

## System Requirements

### Recommended Server Specifications

#### Minimum Viable (Testing/Small Club <50 members)
- **RAM**: 2GB
- **CPU**: 1-2 cores
- **Disk**: 20GB
- **Notes**: Tight but functional. PostgreSQL defaults are tuned for this.

#### Recommended (Small-Medium Club 50-200 members)
- **RAM**: 4GB
- **CPU**: 2 cores
- **Disk**: 40GB
- **Notes**: Comfortable headroom for growth, multiple concurrent users, background tasks.

#### Comfortable (Medium-Large Club 200-500 members)
- **RAM**: 8GB
- **CPU**: 4 cores
- **Disk**: 80GB
- **Notes**: Handles peak usage (weekend operations), large datasets, analytics queries.

#### Component Memory Breakdown (4GB example)

| Component | RAM Usage | Notes |
|-----------|-----------|-------|
| Ubuntu 24.04 | ~500MB | Base OS |
| PostgreSQL | ~800MB | Shared buffers + cache |
| Gunicorn (3 workers) | ~600MB | 3×200MB per worker |
| NGINX | ~50MB | Minimal footprint |
| System buffer/cache | ~2GB | File caching, performance |
| **Total** | **~4GB** | |

#### Disk Space Breakdown

| Directory | Typical Size | Growth Rate |
|-----------|-------------|-------------|
| OS + packages | ~5GB | Static |
| Django app | ~500MB | Minimal |
| PostgreSQL data | 500MB-5GB | 1-2GB/year |
| Media uploads | 1-10GB | Varies by usage |
| Backups (7-day retention) | 3-20GB | ~7× daily size |
| Logs | 100MB-1GB | Rotated |
| **Recommended** | **40-80GB** | |

#### Performance Tuning for Larger Servers

If you allocate more RAM, update these in `group_vars/single_host/vars.yml`:

```yaml
# For 4GB RAM server
postgresql_shared_buffers: "512MB"        # 12.5% of RAM
postgresql_effective_cache_size: "3GB"    # 75% of RAM
postgresql_work_mem: "8MB"
m2s_gunicorn_workers: 5                   # (2 × 2 cores) + 1

# For 8GB RAM server
postgresql_shared_buffers: "1GB"          # 12.5% of RAM
postgresql_effective_cache_size: "6GB"    # 75% of RAM
postgresql_work_mem: "16MB"
m2s_gunicorn_workers: 9                   # (2 × 4 cores) + 1
```

#### Cloud VPS Cost Comparison

| Provider | Specs | Monthly Cost |
|----------|-------|--------------|
| DigitalOcean | 2GB / 1 CPU / 50GB | $12 |
| DigitalOcean | 4GB / 2 CPU / 80GB | $24 |
| Linode | 4GB / 2 CPU / 80GB | $24 |
| Hetzner | 4GB / 2 CPU / 80GB | €5 (~$5) |
| **GKE (comparison)** | **~$70-150/month** | |

## Quick Start

### Prerequisites

1. **Target Server**: Ubuntu with SSH access and APT repositories that provide `python3.14`, `python3.14-venv`, and `python3.14-dev`. See the [single-host deployment guide](../../docs/single-host-ansible-deployment.md#djangogunicorn-application) when upgrading an existing installation.
2. **Control Machine**: Any machine with Ansible 2.10+ installed
3. **Domain Name**: A domain pointing to your server (for SSL)

### Step 1: Install Ansible

```bash
# On Ubuntu/Debian
pip install ansible

# Or using pipx (recommended)
pipx install ansible
```

### Step 2: Clone the Repository

```bash
git clone https://github.com/pietbarber/Manage2Soar.git
cd Manage2Soar/infrastructure/ansible
```

### Step 3: Configure Inventory

```bash
cp inventory/single_host.yml.example inventory/single_host.yml
```

Edit `inventory/single_host.yml`:

```yaml
all:
  children:
    single_host:
      hosts:
        m2s-server:
          ansible_host: your-server-ip-or-hostname
          ansible_user: your-ssh-user
```

### Step 4: Configure Variables

Create the variables directory:

```bash
mkdir -p group_vars/single_host
```

Copy and customize the variable files:

```bash
cp group_vars/single_host.vars.yml.example group_vars/single_host/vars.yml
# Edit vars.yml with your club's configuration
```

### Step 5: Set Up Encrypted Secrets (Vault)

Create a vault password file:

```bash
# Generate a strong password
openssl rand -base64 32 > ~/.ansible_vault_pass
chmod 600 ~/.ansible_vault_pass
```

Create the encrypted vault file:

```bash
ansible-vault create group_vars/single_host/vault.yml \
  --vault-password-file ~/.ansible_vault_pass
```

Add your secrets (the editor will open):

```yaml
---
ansible_become_password: "your-sudo-password"
vault_postgresql_password: "generate-strong-password"
vault_django_secret_key: "generate-50-char-secret"
# Only when the club uses Contact Us Turnstile (issue #1099):
# vault_turnstile_encryption_key: "generate-once-fernet-key"
```

Generate secure values:

```bash
# PostgreSQL password
openssl rand -base64 32

# Django secret key
python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"

# Turnstile credential encryption key (issue #1099). Generate ONCE per
# deployment and back it up: playbooks never regenerate it, and rotating it
# requires re-encrypting stored credentials (docs/turnstile-contact-protection.md).
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Step 6: Test Connection

```bash
ansible -i inventory/single_host.yml all -m ping \
  --vault-password-file ~/.ansible_vault_pass \
  -e "@group_vars/single_host/vault.yml"
```

### Step 7: Deploy

```bash
ansible-playbook -i inventory/single_host.yml \
  --vault-password-file ~/.ansible_vault_pass \
  -e "@group_vars/single_host/vault.yml" \
  -e "@group_vars/single_host/vars.yml" \
  playbooks/single-host.yml
```

## Directory Structure

```
infrastructure/ansible/
├── docs/
│   ├── gke-deployment-guide.md         # GKE app deployment documentation
│   └── gke-cluster-provisioning-guide.md  # GKE cluster provisioning docs
├── inventory/
│   ├── single_host.yml.example         # Single-host inventory template
│   ├── gcp_app.yml.example             # GKE app deployment inventory
│   └── gcp_cluster.yml.example         # GKE cluster provisioning inventory
├── group_vars/
│   ├── single_host/                    # Single-host config (gitignored)
│   │   ├── vars.yml                    # Non-secret variables
│   │   └── vault.yml                   # Encrypted secrets
│   ├── gcp_app/                        # GKE app config (gitignored)
│   │   ├── vars.yml                    # GCP/GKE variables
│   │   └── vault.yml                   # Encrypted secrets
│   ├── gcp_cluster/                    # GKE cluster config (gitignored)
│   │   ├── vars.yml                    # Cluster variables
│   │   └── vault.yml                   # Optional secrets
│   ├── single_host.vars.yml.example
│   ├── single_host.vault.yml.example
│   ├── gcp_app.vars.yml.example        # GKE app variables template
│   ├── gcp_app.vault.yml.example       # GKE app secrets template
│   ├── gcp_cluster.vars.yml.example    # GKE cluster variables template
│   └── gcp_cluster.vault.yml.example   # GKE cluster secrets template
├── playbooks/
│   ├── single-host.yml                 # Single-host deployment
│   ├── gcp-app-deploy.yml              # GKE app deployment
│   ├── gcp-cluster-provision.yml       # GKE cluster provisioning
│   ├── test-postgresql.yml             # PostgreSQL testing
│   ├── test-nginx.yml                  # NGINX testing
│   └── test-m2s-app.yml                # Application testing
└── roles/
    ├── gke-deploy/                     # GKE deployment role
    ├── postgresql/                     # Database role
    ├── nginx/                          # Web server role
    ├── m2s-app/                        # Django application role
    ├── postfix/                        # Mail server (optional)
    ├── opendkim/                       # DKIM signing (optional)
    └── rspamd/                         # Spam filtering (optional)
```

## Roles

### postgresql

Installs and configures PostgreSQL 17:
- Creates M2S database and user
- Configures performance settings
- Sets up automated daily backups
- Enables logrotate

### nginx

Configures NGINX as reverse proxy:
- Optional Let's Encrypt SSL (certbot)
- Rate limiting and security headers
- Gzip compression
- Static and media file serving

### m2s-app

Deploys the Django application:
- Git-based deployment from repository
- Python virtual environment
- Gunicorn WSGI server with systemd
- Automated migrations and collectstatic
- Environment file configuration

### postfix (optional)

Installs and configures Postfix mail server:
- Send-only MTA for transactional emails
- SASL authentication support (for future use)
- TLS encryption for outbound mail
- Optional SMTP relay support (for cloud providers that block port 25)

### opendkim (optional)

Configures DKIM email signing:
- Automatic key generation
- Integration with Postfix
- Outputs DNS record requirements

### rspamd (optional)

Spam filtering for inbound mail:
- Only enabled if `mail_server_receive_enabled: true`
- Redis-backed for rate limiting and history
- Milter integration with Postfix for inbound mail only (no effect on send-only outbound mail)

## Mail Server Configuration

Enable mail server functionality by setting `mail_server_enabled: true` in your `vars.yml`.

### Basic Setup (Sending Only)

For most clubs, you only need to send transactional emails (notifications, password resets):

```yaml
# group_vars/single_host/vars.yml
mail_server_enabled: true
mail_hostname: "{{ m2s_domain }}"
mail_domain: "{{ m2s_domain }}"
```

Add the SMTP password to your vault:

```yaml
# group_vars/single_host/vault.yml
vault_local_submission_password: "generate-with-openssl-rand"
```

For send-only deployments, Django keeps the configured SMTP host and port. The default local Postfix route uses TLS and SMTP AUTH on port 587. If Django connects directly to an external SMTP provider, supply that provider's username and password instead.
### DNS Records Required

After deployment, add these DNS records:

#### SPF Record
```
Type: TXT
Name: @ (or your domain)
Value: v=spf1 a mx ip4:YOUR-SERVER-IP ~all
```

#### DKIM Record
The playbook will output the DKIM record path. Get the value with:
```bash
ssh your-server
# Keys are stored in {club_prefix}.{mail_domain} format due to multi-tenant OpenDKIM role
# Example: if club_prefix=msc and mail_domain=mountainsoaring.org:
cat /etc/opendkim/keys/msc.mountainsoaring.org/default.txt
```

**IMPORTANT**: Despite the directory structure using `{club_prefix}.{mail_domain}`,
your mail is sent FROM your actual `mail_domain` (e.g., m2s.yourclub.com), NOT from
a prefixed subdomain. The OpenDKIM role correctly signs emails for `mail_domain`.
Your DNS records should use `mail_domain` only, not `club_prefix.mail_domain`.

This directory structure exists to support multi-tenant hosting where multiple clubs
share one mail server. For single-host deployments, there will be one directory.

Add as TXT record:
```
Type: TXT
Name: default._domainkey
Value: (paste content from file)
```

#### DMARC Record (Recommended)
```
Type: TXT
Name: _dmarc
Value: v=DMARC1; p=quarantine; rua=mailto:postmaster@yourdomain.com
```

### Using an SMTP Relay

Some cloud providers (GCP, Azure, AWS) block outbound port 25. Use an SMTP relay service:

```yaml
# group_vars/single_host/vars.yml
mail_server_enabled: true
smtp_relay_host: "mail.smtp2go.com"
smtp_relay_port: 587

# group_vars/single_host/vault.yml
vault_smtp_relay_username: "your-smtp2go-username"
vault_smtp_relay_password: "your-smtp2go-password"
```

Popular relay services:
- **SMTP2GO**: Good free tier, reliable
- **SendGrid**: 100 emails/day free
- **Mailgun**: Developer-friendly
- **Amazon SES**: Low cost at scale

### Testing Mail Delivery

After deployment, test with:

```bash
ssh your-server
echo "Test email from M2S" | mail -s "Test" your-email@example.com
```

Check delivery at [mail-tester.com](https://www.mail-tester.com) for spam score.

### Django Email Configuration

Deployments with both mail flags enabled configure Django to submit through the local Postfix list listener:

```yaml
# Automatically set in .env
EMAIL_BACKEND: django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST: 127.0.0.1
EMAIL_PORT: 10026  # Loopback-only authenticated submission
EMAIL_USE_TLS: false  # Traffic stays on the host
EMAIL_HOST_USER: m2s-app@your-mail-domain
EMAIL_HOST_PASSWORD: "<vault_local_submission_password>"
```

If Django previously submitted directly to a provider, configure `smtp_relay_host` and its credentials for Postfix before switching. Set `m2s_allow_direct_mail_delivery: true` only if direct MX delivery is intended. Use a full single-host deployment or select both roles with `--tags app,mail` so the loopback listener is installed before Django switches routes. A mail-only run updates the mail server. Set `m2s_smtp_host_is_local: true` if your previous SMTP hostname is a custom DNS alias for the local Postfix server. Postfix expands local mailing lists before relaying their messages.

To disable inbound lists after switching to the loopback listener, set `mail_server_receive_enabled: false` and deploy with `--tags app` first. Once Django restarts with its configured SMTP host and port, deploy the mail roles. Configure the replacement SMTP route before starting the rollback.

Keep `vault_email_host_user` and `vault_email_host_password` for the external provider if app-only rollback will use it. Local-only inventories can continue to use `vault_email_host_password` for Postfix until they set the dedicated local submission password.

Credential rotation on a single host happens through the vault values behind the pinned list: update `vault_local_submission_password` (and `m2s_email_username` if the username also changes), because `single-host.yml` passes `smtp_auth_users` to the postfix role as a play-level role parameter built from those values, and a role parameter overrides anything set in `group_vars` — adding a second entry there has no effect on a single-host deployment. The postfix role never rebuilds sasldb: for each listed user it runs `saslpasswd2 -p -c -u <mail_domain> <username>`, creating the account when it is absent or overwriting the password when it already exists. SASL entries therefore persist across runs, and dropping an entry from `smtp_auth_users` does not remove that SASL account; removal requires a manual `saslpasswd2 -d -u <mail_domain> <username>` on the host. Changing the password for an existing username takes effect during the mail-role run, before Django activates its new `.env` and restarts gunicorn, so a deployment failure after the SASL update can interrupt mail until the deployment succeeds.

Postfix then handles:
- DKIM signing via OpenDKIM milter (configured automatically by the opendkim role tasks)
- TLS encryption for outbound delivery
- Optional SMTP relay authentication (if configured with `smtp_relay_host`)

## Configuration Reference

### Essential Variables (vars.yml)

| Variable | Description | Example |
|----------|-------------|---------|
| `club_name` | Your club's name | `"Mountain Soaring Club"` |
| `club_prefix` | Short prefix | `"msc"` |
| `m2s_domain` | Domain name | `"m2s.mountainsoaring.org"` |
| `postgresql_database` | Database name | `"m2s"` |
| `postgresql_user` | Database user | `"m2s"` |
| `nginx_ssl_enabled` | Enable HTTPS | `true` |
| `letsencrypt_email` | Email for certificates | `"admin@club.org"` |
| `mail_server_enabled` | Enable Postfix | `false` |
| `mail_hostname` | Mail server FQDN | `"{{ m2s_domain }}"` |
| `smtp_relay_host` | External relay | `"mail.smtp2go.com"` |

### Secret Variables (vault.yml)

| Variable | Description |
|----------|-------------|
| `ansible_become_password` | Sudo password |
| `vault_postgresql_password` | Database password |
| `vault_django_secret_key` | Django secret key |
| `vault_google_oauth_client_id` | Google OAuth (optional) |
| `vault_google_oauth_client_secret` | Google OAuth (optional) |
| `vault_local_submission_password` | Local Postfix submission password (if mail enabled) |
| `vault_email_host_password` | External SMTP password or legacy local-only submission password |
| `vault_smtp_relay_username` | Relay username (if using relay) |
| `vault_smtp_relay_password` | Relay password (if using relay) |

## Post-Deployment

### Create Django Superuser

```bash
ssh your-server
sudo -u m2s /opt/m2s/manage.sh createsuperuser
```

### View Logs

```bash
# Gunicorn
sudo tail -f /var/log/m2s/gunicorn-error.log

# NGINX
tail -f /var/log/nginx/m2s_access.log

# Application
tail -f /var/log/m2s/django.log
```

### Service Management

```bash
# Restart application
sudo systemctl restart gunicorn

# Restart web server
sudo systemctl restart nginx

# Check status
sudo systemctl status gunicorn nginx postgresql
```

## Updating the Application

To update to the latest version:

```bash
ansible-playbook -i inventory/single_host.yml \
  --vault-password-file ~/.ansible_vault_pass \
  -e "@group_vars/single_host/vault.yml" \
  -e "@group_vars/single_host/vars.yml" \
  -e "m2s_force_migrate=true" \
  -e "m2s_force_collectstatic=true" \
  playbooks/single-host.yml
```

## Troubleshooting

### Connection Refused

Check if services are running:

```bash
sudo systemctl status postgresql nginx gunicorn
```

### 502 Bad Gateway

Gunicorn is not running. Check logs:

```bash
journalctl -u gunicorn -n 50
```

### 500 Internal Server Error

Django application error. Check:

```bash
tail -f /var/log/m2s/django.log
```

### SSL Certificate Issues

Manually request certificate:

```bash
sudo certbot --nginx -d your-domain.com
```

## Single-host scheduled tasks

The app role installs systemd timers matching the active GKE Django jobs.
Use `m2s_cronjobs_enabled: false` to disable them all, or set
`m2s_disabled_scheduled_jobs` to a list of job names to disable individually.
Redeploy with `--tags scheduled_jobs` to apply these controls. The separate
login-attempt cleanup timer is managed independently.
Output is appended to `/var/log/m2s/cron.log` with daily rotation.
See [scheduled Django jobs](../../docs/single-host-ansible-deployment.md#scheduled-django-jobs)
for schedules, configuration, exclusions, and VM validation, and
[cronjob architecture](../../docs/cronjob-architecture.md) for locking.

## Security Recommendations

1. **Firewall**: Enable UFW and only allow ports 22, 80, 443
2. **SSH**: Disable password auth, use key-based only
3. **fail2ban**: Installed and configured automatically
4. **Automatic Security Updates**: See section below
5. **Backups**: PostgreSQL backups are automatic; also backup `/var/www/m2s/media`

### Automatic Security Updates

Both the mail server and database server are configured with `unattended-upgrades` to automatically install security patches daily. This is a critical security feature that keeps servers protected without manual intervention.

**What Gets Updated:**
- Ubuntu security patches only (noble-security origin)
- Ubuntu ESM security updates (noble-apps-security, noble-infra-security)
- Regular package updates are NOT installed automatically (must be done manually)

**Update Schedule:**
- Daily checks run via systemd timers around 6:00-6:45 AM UTC
- Updates install automatically if security patches are available
- Services restart if required (e.g., OpenSSL library updates)

**Verify unattended-upgrades is Running:**

```bash
# Check service status
sudo systemctl status unattended-upgrades.service

# View update schedule
systemctl list-timers apt-daily*

# Check recent update activity
sudo tail -n 30 /var/log/unattended-upgrades/unattended-upgrades.log
```

**Expected Output:**
- Service should show "active (running)" since server boot
- Timers should show daily schedule (NEXT/LEFT columns)
- Logs should show recent upgrade activity with package names

**Configuration:**
- Config file: `/etc/apt/apt.conf.d/50unattended-upgrades`
- Default Ubuntu 24.04 settings are used
- Automatic reboots: Currently disabled (manual reboots required for kernel updates)

**Troubleshooting:**
If updates aren't running:
1. Check systemd timers: `systemctl list-timers apt-daily*`
2. View recent logs: `sudo journalctl -u unattended-upgrades.service`
3. Manually trigger update: `sudo unattended-upgrade --debug --dry-run`

**Note:** For non-security package updates (e.g., Apache version bumps, new Python releases), you must manually run `apt update && apt upgrade` after reviewing available updates.

---

# GKE Deployment

For deploying to Google Kubernetes Engine (GKE), see the comprehensive guide:

📘 **[GKE Deployment Guide](docs/gke-deployment-guide.md)**

GKE deployment features:
- **Multi-tenant support** - Deploy multiple soaring clubs to one cluster
- **Automatic rollback** - Failed deployments automatically roll back
- **Kubernetes secrets** - Secure secrets management via Ansible Vault
- **CronJob management** - Scheduled Django management commands
- **Docker image versioning** - Automatic tagging with git commit hashes

Quick start:

```bash
# Full GKE deployment
ansible-playbook -i inventory/gcp_app.yml \
  --vault-password-file ~/.ansible_vault_pass \
  playbooks/gcp-app-deploy.yml
```

## License

Same as Manage2Soar - see main repository LICENSE.

### Single-host deployment performance

The single-host playbook refreshes package indexes on the first relevant package
operation of each invocation and reuses that refresh across PostgreSQL, app, and
NGINX roles. Adding or changing an APT repository still refreshes its indexes.
Standalone role use retains its normal refresh behavior.

Configure this in `group_vars/single_host/vars.yml` (both single-host variable
examples include the option):

```yaml
# Default true for the single-host playbook; false disables refresh sharing.
m2s_share_apt_cache: true
```

Inventory/group-vars values are honored. For a one-off override, append
`-e m2s_share_apt_cache=false` to the deployment command. This option controls
reuse within one deployment, not a cache TTL or Django/application caching.
Existing `cache_valid_time` settings are retained. `m2s_apt_cache_refreshed` is
internal per-run state and should not be set in configuration.

Scheduled service and timer templates are rendered on the controller and
reconciled by the role-local `m2s_scheduled_jobs` module in one remote call.
Every run checks file contents, root ownership, permissions, and timer state;
missing files and stopped/disabled timers are repaired. Changed schedules restart
the affected timer, while unchanged active timers keep running. Removed job
timers are stopped and disabled; the separately managed login-cleanup timer is
excluded. Check mode predicts changes without writing units or changing systemd.
No rsync or additional remote Python package is required.

For inbound mail, the shared Rspamd role also renders its static configuration
locally and reconciles the eleven allowlisted files in one remote call. Every run
checks content and permissions, preserves existing ownership where it was not
explicitly configured, and enforces `_rspamd` ownership for rejection messages.
Only actual file repairs notify the existing restart handler. Generated whitelist
and protected-list maps remain separately managed with their existing safeguards.
This applies to single-host and dedicated mail-server playbooks, including GCP;
there is no new configuration option or runtime dependency.


To profile an ordinary update, prefix the existing `ansible-playbook` command
with `ANSIBLE_CALLBACKS_ENABLED=ansible.posix.profile_tasks,ansible.posix.timer`
and `PROFILE_TASKS_TASK_OUTPUT_LIMIT=50` (requires the ansible.posix collection).
