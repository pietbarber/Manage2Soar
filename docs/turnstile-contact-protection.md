# Contact Form Turnstile Protection (Issue #1099)

Optional per-tenant [Cloudflare Turnstile](https://developers.cloudflare.com/turnstile/)
spam protection for the public **Contact Us** form. Each club enables it
independently; when disabled, the form behaves exactly as it did before.

The secret key is provisioned through Ansible Vault into each deployment's
environment. It is **never** stored in the database, committed to source
control, exposed in HTML, or written to logs. Admin indicators show only
whether credentials are *present*, never their values.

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

## 1. Create the tenant's Turnstile widget

1. Sign in at <https://dash.cloudflare.com/?to=/:account/turnstile>.
2. **Add widget**. Name it after the club and the Contact Us form.
3. Set the widget's **hostnames**: every domain that serves the contact form
   for this tenant, including any `www.` aliases the club actually uses
   (e.g. `testclub.com` **and** `www.testclub.com`). Turnstile rejects tokens
   issued on hostnames not listed here.
4. Note the **site key** (public, goes in the admin form) and the **secret
   key** (sensitive, goes in the vault — see below).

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

## 3. Provision the secret key (Ansible Vault)

The secret reaches Django as the `CLOUDFLARE_TURNSTILE_SECRET_KEY` environment
variable. It is defined **once per deployment** in the Ansible vault and
consumed by the deployment templates:

| Deployment style | Vault variable | Consuming template |
|---|---|---|
| GKE (multi/single tenant) | `vault_cloudflare_turnstile_secret_key` in `gcp_app.vault.yml` | `infrastructure/ansible/roles/gke-deploy/templates/k8s-secrets.yml.j2` (guarded block — only rendered when the variable is defined) |
| Single host `.env` | `vault_cloudflare_turnstile_secret_key` in `localhost.vault.yml` | `infrastructure/ansible/roles/m2s-app/templates/env.j2` |
| Single host settings | same | `infrastructure/ansible/roles/m2s-app/templates/settings_single_host.py.j2` |

Example vault entry (see the `.example` files for the full comments):

```yaml
# infrastructure/ansible/group_vars/gcp_app.vault.yml (gitignored, encrypted)
vault_cloudflare_turnstile_secret_key: "0x4AAAAAA..."
```

Apply with the usual playbook run, e.g.:

```bash
cd infrastructure/ansible
ansible-playbook -i inventory/gcp_app.yml \
  --vault-password-file ~/.ansible_vault_pass \
  playbooks/gcp-app-deploy.yml --tags secrets
```

Tenants are isolated by construction: each deployment renders only its own
vault value (proven by the template-rendering tests in
`infrastructure/ansible/roles/m2s-app/tests/test_turnstile_secret_templates.py`).

Optional tuning: `TURNSTILE_VERIFY_TIMEOUT` (seconds) bounds the siteverify
HTTP call; invalid or missing values fall back to 5s and are clamped to
`[0.5, 30]`.

## 4. Enable per tenant

1. **Admin → Site configuration** (edit the singleton row).
2. In the **Contact Information** fieldset:
   - check **Enable Turnstile for Contact Us**
   - paste the public **site key**
   - fill **Allowed Turnstile hostnames** if the form is served on aliases
     (step 2)
3. The read-only indicators show **Configured / Not configured** for the site
   key and the secret. They reflect *presence only* — wrong-but-present
   credentials surface at runtime as `configuration-error` logs and webmaster
   alerts.
4. If the tenant is enabled while either key is missing, the change form shows
   a warning naming what is missing; submissions are blocked until it is fixed.

## 5. Verify

Cloudflare publishes [documented test keys](https://developers.cloudflare.com/turnstile/troubleshooting/testing/)
for exactly this purpose:

- site key `1x00000000000000000000AA` — widget always passes
- secret `1x0000000000000000000000000000000AA` — siteverify always succeeds

Temporarily enable the tenant with the test site key, set the test secret in
the environment, and submit the contact form: the message should save, the
email/notification path should run, and a `VisitorContact` row should appear.
Then restore the real keys. (Also worth one check with the always-fail widget
key `2x00000000000000000000AB`: submissions are rejected with a retry message
and no webmaster alert.)

## 6. Troubleshooting

### Symptom → diagnosis

| Symptom | Likely cause | Fix |
|---|---|---|
| Form says verification is "temporarily unavailable" (GET, no widget) | Enabled but site key or secret missing | Admin warning names which; provision it (steps 3–4) |
| Submissions blocked, `[Turnstile configuration]` alert in webmaster notifications, `configuration-error` in logs | Secret/site key present but **invalid** (rotated, typo, wrong tenant) | Re-provision from the Cloudflare dashboard; the indicator only proves presence |
| Visitor sees "couldn't complete the spam verification… try again" repeatedly | Ordinary token failures (`invalid-token`) — bot-like browsers, heavy ad/tracker blocking | Nothing to fix if occasional; persistent cluster may indicate a widget/hostname misconfiguration |
| Visitor sees "verification expired… complete it again" | Token aged out or was reused (`expired-or-duplicate`) | Normal; widget re-renders automatically |
| Rejected with no obvious visitor fault, logs show `hostname-mismatch` | Token issued on a hostname not in the permitted list | Add the hostname in Cloudflare **and** in `turnstile_allowed_hostnames` (step 2) |
| Submissions blocked with repeated `service-error` / `timeout` WARNING logs during a Cloudflare outage | Cloudflare-side or network problem | Transient, and **no webmaster alert fires** (only `configuration-error` alerts); for a long outage see the guidance below |

### Log categories → Cloudflare error codes

Logs (`utils.turnstile`, `cms.views`) record **outcome categories, Cloudflare
error codes, HTTP status codes, and rejected hostnames only** — never tokens,
secrets, response bodies, or message contents:

| Category | Cloudflare codes / cause | Webmaster alert? |
|---|---|---|
| `invalid-token` | `missing-input-response`, `invalid-input-response`; also the fail-closed default for any unknown or absent error codes | No |
| `expired-or-duplicate` | `timeout-or-duplicate` | No |
| `configuration-error` | `missing-input-secret`, `invalid-input-secret` (Cloudflare returns these with HTTP 400), or enabled-but-unconfigured tenant | **Yes** (the only alerting category) |
| `service-error` | `bad-request`, `internal-error`, network failure, non-200 without credential codes, malformed JSON | No |
| `timeout` | our bounded request timeout fired | No |
| `invalid-response` | `success: true` with missing/blank/malformed hostname | No |
| `hostname-mismatch` | token hostname not in the tenant's permitted list | No |

### Cloudflare outage

If Cloudflare's Turnstile is down or unreachable for an extended period, the
contact form cannot verify tokens and submissions are blocked (fail closed —
the app **never auto-disables** protection). To keep the form usable during a
long outage, a webmaster can explicitly uncheck **Enable Turnstile for
Contact Us** in the admin; the form reverts to honeypot + keyword filtering
only. Re-enable it when Cloudflare recovers — credentials can be left in
place; disabling does not clear the site key or the vault secret.

### Disabling while retaining credentials

Unchecking the enable box is sufficient: the site key and `turnstile_allowed_hostnames`
stay saved, and the vault secret stays provisioned, so re-enabling later is a
single checkbox. To fully decommission for a tenant, also remove
`vault_cloudflare_turnstile_secret_key` from that deployment's vault and clear
the site key in the admin.

## References

- Cloudflare server-side validation: <https://developers.cloudflare.com/turnstile/get-started/server-side-validation/>
- Cloudflare testing docs (test keys): <https://developers.cloudflare.com/turnstile/troubleshooting/testing/>
- Code: `utils/turnstile.py` (verification), `cms/views.py` (`contact()`),
  `siteconfig/models.py` (fields + hostname validation),
  `cms/templates/cms/contact.html` (widget),
  `siteconfig/admin.py` (indicators + warning)
