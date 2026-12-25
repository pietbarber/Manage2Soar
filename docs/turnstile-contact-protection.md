# Contact Form Turnstile Protection (Issue #1099)

Optional per-tenant [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/)
spam protection for the public **Contact Us** form. Each club enables it
independently; when disabled, the form behaves exactly as it did before.

The secret key is entered by an authorized administrator in **Admin → Site
configuration → Contact Information**. It is encrypted with a dedicated,
per-deployment `TURNSTILE_SECRET_ENCRYPTION_KEY` before being stored in
`SiteConfiguration`. Plaintext is never stored in that model, committed to source
control, exposed in HTML, or written to logs. The encrypted field is write-only through
the admin form; admin indicators show only whether credentials are *present*,
never their values.

## How it works

- The tenant admin enables protection in **Admin → Site configuration →
  Contact Information** (`turnstile_contact_enabled`, default off) and pastes
  the widget's public **site key** (`turnstile_site_key`).
- When enabled, the form renders the Turnstile widget. On submit, the server
  verifies the visitor's token with Cloudflare's siteverify API *before*
  saving anything. Honeypot and keyword checks still run first, so known spam
  never reaches Cloudflare.
- Rejected submissions save nothing, send no email, and create no
  member-manager notification; the visitor's typed text is preserved on the
  re-rendered form.
- If enabled but the site key or secret is missing/misconfigured, submissions
  are **blocked** (never silently accepted) and webmaster-role users receive an
  in-app operational alert (marker `[Turnstile configuration]`, deduplicated
  for one hour).
- Verification service failures (`service-error`, `timeout`,
  `invalid-response`) also block submissions and alert webmasters, under a
  separate `[Turnstile service]` marker with its own one-hour dedup, so a
  Cloudflare outage neither mingles with — nor is muted by — configuration
  alerts.

## 1. Create the tenant's Turnstile widget

1. Sign in at <https://dash.cloudflare.com/?to=/:account/turnstile>.
2. **Add widget**. Name it after the club and the Contact Us form.
3. Set the widget's **hostnames**: every domain that serves the contact form
   for this tenant, including any `www.` aliases the club actually uses
   (e.g. `testclub.com` **and** `www.testclub.com`). Turnstile rejects tokens
   issued on hostnames not listed here.
4. Note the **site key** (public, goes in the admin form) and the **secret
   key** (sensitive, goes in the write-only admin credential field — see below).

## 2. Mirror alias hostnames in the tenant configuration

The server-side check compares the hostname Cloudflare reports for the token
against an explicit list derived **only** from the tenant's own configuration:

- `domain_name`
- the hostname of `canonical_url` (when set)
- every line of `turnstile_allowed_hostnames`

There is no automatic `www.` handling and `ALLOWED_HOSTS` is deliberately not
consulted (it serves a different purpose and may contain non-public entries).
So if the form is reachable on `www.testclub.com` but `domain_name` is
`testclub.com`, add to **Site configuration → Contact Information →
Allowed Turnstile hostnames** (one bare hostname per line, no scheme/path/port):

```
www.testclub.com
```

Malformed lines (scheme prefixes, spaces, ports, empty labels) are rejected at
save time with an error naming the offending line, so a typo cannot quietly
block legitimate submissions.

## 3. Provision the encryption key and enter the secret

Each deployment must have its own valid Fernet key in
`TURNSTILE_SECRET_ENCRYPTION_KEY`. Do not reuse the Django signing key or use
a shared fallback key. The key is used only to encrypt/decrypt the stored
credential and must never appear in logs, HTML, fixtures, or error messages.

**Provisioning (Ansible).** The key lives in the deployment's Ansible Vault:

- `vault_turnstile_encryption_key` for single-tenant deployments.
- `vault_turnstile_encryption_key_<prefix>` for multi-tenant GKE
  deployments: the `gke-deploy` role resolves the deploying tenant's
  suffixed variable and never falls back to the unsuffixed global, so one
  club's key can never encrypt (or decrypt) another club's credential. The
  same per-tenant suffix applies to the legacy import secret
  (`vault_cloudflare_turnstile_secret_key_<prefix>`).

The deployment tooling renders it:

- **Single host:** the `m2s-app` role renders it into `.env`
  (`TURNSTILE_SECRET_ENCRYPTION_KEY=…`, file mode 0600, never shown in diffs).
- **GKE:** the `gke-deploy` role renders it into the tenant Kubernetes Secret
  with `no_log` enabled and the rendered manifest deleted after apply.

Generate it **once per deployment**, before the first deploy:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

and store the value in the vault (see the commented entry in
`infrastructure/ansible/group_vars/localhost.vault.yml.example` and Step 5 of
`infrastructure/ansible/README.md`). Playbooks only *preserve* the value across
runs — no task ever generates, rotates, or regenerates it, and an empty value
is treated as "not configured" (the credential flow fails closed). If the key
is set but malformed, `manage.py check` fails with system check
`siteconfig.E001` (the message never includes the key), so a bad deploy-time
value surfaces immediately instead of degrading every stored credential to a
runtime error.

**Migration ordering.** Migration `siteconfig.0065` imports any legacy
`CLOUDFLARE_TURNSTILE_SECRET_KEY` by encrypting it with this key, so on an
upgrading deployment both variables — the legacy secret and
`TURNSTILE_SECRET_ENCRYPTION_KEY` — must be present in the same `.env` /
Kubernetes Secret **before** `migrate` runs. If the legacy secret is not
set, the migration silently skips (there is nothing to import). If the
legacy secret *is* set but either variable is unavailable or encryption
fails, the migration logs a warning (exception class name only — never key
material or ciphertext) and leaves any existing stored value unchanged;
because Django migrations run exactly once, the remedies are for an
administrator to enter the secret in the admin (step 4), or to add a small
follow-up data migration that repeats the import once both variables are
provisioned. The one detectable version of this mistake — the legacy
secret set but the encryption key not — is reported by `manage.py check`
as system check `siteconfig.W001` before `migrate` ever runs.

The secret itself is entered in the admin's **Turnstile secret key** field:

- Leave it blank to preserve the existing encrypted credential.
- Enter a new value to encrypt and replace/rotate the credential.
- Use **Clear the stored Turnstile secret** to remove it explicitly. Choosing
  both replacement and clearing is rejected as ambiguous.

On a brand-new deployment there is no legacy value to import: the field
remains blank and an administrator must enter the credential (steps 3–4
below). The legacy `CLOUDFLARE_TURNSTILE_SECRET_KEY` variable is read only
by migration `siteconfig.0065` — runtime never consults it — so once the
migration has run on a deployment the variable can be removed from that
deployment's configuration.

Optional tuning: `TURNSTILE_VERIFY_TIMEOUT` (seconds) bounds the siteverify
HTTP call; malformed, NaN/inf, and non-positive values fall back to 5s and
log a warning naming the variable, and the value is clamped to `[0.5, 30]`.
The deployment templates do not render this variable. Do not add it to the
single-host `.env` by hand — that file is regenerated from
`infrastructure/ansible/roles/m2s-app/templates/env.j2` on every run, so
manual edits are silently discarded. Use the supported hooks instead:
`m2s_extra_env_vars` (single-host inventory variable, rendered into the
`.env`) or `gke_extra_env` (GKE Kubernetes Secret "additional settings").

## 4. Enable per tenant

1. **Admin → Site configuration** (edit the singleton row).
2. In the **Contact Information** fieldset:
   - check **Enable Turnstile for Contact Us**
   - paste the public **site key**
   - enter the sensitive **secret key** in the write-only credential field
   - fill **Allowed Turnstile hostnames** if the form is served on aliases
     (step 2)
3. The read-only indicators show **Configured / Not configured** for the site
   key and the secret. They reflect *presence only* — wrong-but-present or
   undecryptable credentials surface at runtime as `configuration-error` logs
   and webmaster alerts.
4. If the tenant is enabled while either key is missing, the change form shows
   a warning naming what is missing; submissions are blocked until it is fixed.

## 5. Verify

Cloudflare publishes [documented test keys](https://developers.cloudflare.com/turnstile/troubleshooting/testing/)
for exactly this purpose:

- site key `1x00000000000000000000AA` — widget always passes
- secret `1x0000000000000000000000000000000AA` — siteverify always succeeds

Temporarily enable the tenant with the test site key, enter the test secret in
the admin credential field, and submit the contact form: the message should
save, the email/notification path should run, and a `VisitorContact` row should
appear. Then restore the real keys. (Also worth one check with the always-fail
widget key `2x00000000000000000000AB`: submissions are rejected with a retry
message and no webmaster alert.)

## 6. Troubleshooting

### Symptom → diagnosis

| Symptom | Likely cause | Fix |
|---|---|---|
| Form says verification is "temporarily unavailable" (GET, no widget) | Enabled but site key or secret missing | Admin warning names which; provision it (steps 3–4) |
| Submissions blocked, `[Turnstile configuration]` alert in webmaster notifications, `configuration-error` in logs | Secret/site key present but **invalid** (rotated, typo, wrong tenant), or stored ciphertext cannot be decrypted | Re-enter the secret from the Cloudflare dashboard; check the deployment encryption key. The indicator only proves presence |
| Visitor sees "couldn't complete the spam verification… try again" repeatedly | Ordinary token failures (`invalid-token`) — bot-like browsers, heavy ad/tracker blocking | Nothing to fix if occasional; persistent cluster may indicate a widget/hostname misconfiguration |
| Visitor sees "verification expired… complete it again" | Token aged out or was reused (`expired-or-duplicate`) | Normal; widget re-renders automatically |
| Rejected with no obvious visitor fault, logs show `hostname-mismatch`, webmasters get a deduplicated `[Turnstile configuration]` alert naming the hostname | Token issued on a hostname not in the permitted list | Add the hostname in Cloudflare **and** in `turnstile_allowed_hostnames` (step 2) |
| Submissions blocked with repeated `service-error` / `timeout` WARNING logs during a Cloudflare outage | Cloudflare-side or network problem | Transient; webmasters get a deduplicated `[Turnstile service]` alert (once per hour); for a long outage see the guidance below |

### Log categories → Cloudflare error codes

Logs (`utils.turnstile`, `cms.views`) record **outcome categories, Cloudflare
error codes, HTTP status codes, and rejected hostnames only** — never tokens,
secrets, response bodies, or message contents:

| Category | Cloudflare codes / cause | Webmaster alert? |
|---|---|---|
| `invalid-token` | `missing-input-response`, `invalid-input-response`; also the fail-closed default for any unknown or absent error codes (their mere presence is logged as a sanitized marker, never the raw values) | No |
| `expired-or-duplicate` | `timeout-or-duplicate` | No |
| `configuration-error` | `missing-input-secret`, `invalid-input-secret` (Cloudflare returns these with HTTP 400), or enabled-but-unconfigured tenant | **Yes** — marker `[Turnstile configuration]` |
| `service-error` | `bad-request`, `internal-error`, network failure, non-200 without credential codes, malformed JSON | **Yes** — marker `[Turnstile service]` |
| `timeout` | our bounded request timeout fired | **Yes** — marker `[Turnstile service]` |
| `invalid-response` | `success: true` with missing/blank/malformed hostname | **Yes** — marker `[Turnstile service]` |
| `hostname-mismatch` | token hostname not in the tenant's permitted list | **Yes** — marker `[Turnstile configuration]` |

### Cloudflare outage

If Cloudflare's Turnstile is down or unreachable for an extended period, the
contact form cannot verify tokens and submissions are blocked (fail closed —
the app **never auto-disables** protection). Webmaster-role users receive an
in-app alert (marker `[Turnstile service]`, deduplicated for one hour) so an
outage is noticed even without visitors reporting it. To keep the form usable
during a long outage, a webmaster can explicitly uncheck **Enable Turnstile
for Contact Us** in the admin; the form reverts to honeypot + keyword
filtering only. Re-enable it when Cloudflare recovers — credentials can be
left in place; disabling does not clear the site key or the encrypted secret.

### Disabling while retaining credentials

Unchecking the enable box is sufficient: the site key and `turnstile_allowed_hostnames`
stay saved, and the encrypted secret stays stored, so re-enabling later is a
single checkbox. To fully decommission for a tenant, clear the stored secret
with the admin clear action and clear the site key. If the deployment encryption
key is ever rotated, see [Key rotation](#key-rotation) — existing ciphertext
cannot be decrypted with the new key.

## 7. Backup, restore, and key rotation

### Backup and restore

The encryption key is as important to backups as the database itself:

- **Back up the key with the database.** The deployment's vault (or the
  `TURNSTILE_SECRET_ENCRYPTION_KEY` value it renders) must be included in the
  deployment's backup/restore runbook. Handle it like the database password:
  encrypted at rest, never printed, never committed.
- **Restoring the database without the key** (or restoring with a different
  key) makes every stored Turnstile secret undecryptable. Nothing leaks — the
  credential flow fails closed — but contact submissions using stored
  credentials surface as `configuration-error` logs and webmaster alerts until
  an administrator re-enters each tenant's secret in the write-only admin
  field to re-encrypt it.
- A wrong or missing key never corrupts the stored value: the encrypted column
  is untouched, and re-entering the secret overwrites it cleanly.

### Key rotation

Rotation is **deliberate and rare** — routine deployments must never change the
key, and no Ansible task generates or rotates it. Changing
`vault_turnstile_encryption_key` (or a tenant's
`vault_turnstile_encryption_key_<prefix>` in multi-tenant mode) makes all
existing stored ciphertext undecryptable, so rotate only with a plan to
re-enter every tenant's secret:

1. Generate a new key (the Fernet one-liner in step 3) and update
   `vault_turnstile_encryption_key` in the Ansible Vault (each tenant's
   suffixed variable in multi-tenant mode).
2. Re-run the deployment playbooks: they render the new value into `.env` /
   the Kubernetes Secret and preserve it on every later run.
3. Re-enter the Turnstile secret for each tenant in **Admin → Site
   configuration** (write-only field) to re-encrypt it under the new key, then
   confirm submissions still verify (step 5).

Rotating the *Cloudflare* widget secret, by contrast, needs **no Ansible
change at all**: the club's public site key and encrypted verification secret
live in `SiteConfiguration`, and an administrator re-enters the new secret in
the write-only admin field, which re-encrypts it under the existing deployment
key.

## References

- Cloudflare server-side validation: <https://developers.cloudflare.com/turnstile/get-started/server-side-validation/>
- Cloudflare testing docs (test keys): <https://developers.cloudflare.com/turnstile/troubleshooting/testing/>
- Code: `utils/turnstile.py` (verification), `cms/views.py` (`contact()`),
  `siteconfig/models.py` (fields + hostname validation),
  `siteconfig/turnstile_crypto.py` (encrypted credential handling),
  `siteconfig/checks.py` (deploy-time key validation, `siteconfig.E001`),
  `siteconfig/migrations/0065_siteconfiguration_turnstile_secret_encrypted.py`
  (legacy migration), `cms/templates/cms/contact.html` (widget), and
  `siteconfig/admin.py` (write-only entry, indicators, and warning)
