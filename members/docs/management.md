# Management Commands & Legacy Data Import

This document describes the management commands for the `members` app, especially those used to import data from the legacy database. It also documents the structure of the legacy tables used in these imports.

## Management Commands

### Legacy Data Import Commands
- `import_members_only`: Imports member records from the legacy `members` table.
- `import_member_biographies`: Imports biographies from the legacy `bios` table.
- `import_member_badges`: Imports badge awards from the legacy `badges_earned` and `badge_link` tables.
- `import_member_photos`: Imports member profile photos from CSV (not from legacy DB).
- `export_member_photos`: Command for exporting member photos.

### Membership Application Management Commands
- `cleanup_approved_applications`: Removes approved membership applications older than 365 days to maintain data retention policies.
- `cleanup_applications_cronjob`: CronJob version of application cleanup with distributed locking for Kubernetes environments.

**Note:** The cleanup commands preserve all application data for 365 days before removal, ensuring adequate time for record-keeping and administrative review.

### Account Commands
- `send_password_reset`: E-mails a password reset link to each address given (Issue #425).

  ```bash
  python manage.py send_password_reset member@example.com
  python manage.py send_password_reset first@example.com second@example.com
  python manage.py send_password_reset --dry-run member@example.com
  python manage.py send_password_reset --allow-dev-mode member@example.com
  python manage.py send_password_reset --allow-non-delivering-backend member@example.com
  ```

  The message is built by the code behind the "Forgot your password?" page: the same templates and the same link, built from the canonical site URL. (The site name in the subject and footer is always the canonical host, with its port if any; the web page uses the host the member was browsing.) No password is changed unless the member follows the link and sets a new one. Members with no local password (for example OAuth-only accounts) receive a link too, which lets them set one.

  The message is worded as if the member asked for it ("If you didn't request this password reset, you can safely ignore this email"), so tell members to expect it before sending. It also says how long the link lasts. That wording is taken from `PASSWORD_RESET_TIMEOUT`, the setting Django enforces: 3 days, Django's default, unless the setting is changed.

  Before sending, the command prints the address the links will point to and the e-mail backend in use, then runs these checks. (Before any of them, in every mode, it stops if the site address is not an `http://` or `https://` URL with a host.)

  - If the backend does not deliver mail (console, file, in-memory or dummy), nothing is sent and the command exits with an error before any reset link is built. The console and file backends would otherwise write working reset links to the terminal or to disk. To check the addresses and accounts on such a system, use `--dry-run`, which builds no link. `--allow-non-delivering-backend` is the opt-in for a test instance: the messages are handed to the backend, each is reported as "Not delivered" rather than "Sent", and the links are written wherever that backend writes them. The flag is refused on a backend that delivers mail.
  - If the links would only work on this machine (a loopback address such as `localhost`), nothing is sent and the command exits with an error. Set the canonical URL in the site configuration first.
  - If the links would not be `https://`, nothing is sent and the command exits with an error: the reset link would travel unencrypted. Set an `https://` canonical URL first.
  - **`EMAIL_DEV_MODE` does not redirect these messages.** As on the web page, they go to the member's own address (see `DirectRecipientPasswordResetForm`). While dev mode is on, the command refuses to send unless `--allow-dev-mode` is given. On a staging system holding real member data, use `--dry-run` first.

  `--dry-run` and `--allow-non-delivering-backend` runs turn the last three checks into warnings. Only loopback addresses are recognised as local: an internal host name or private address is not refused, so read the "Links will point to" line of a `--dry-run` before a real run.

  "Sent" means the e-mail backend accepted the message, not that it reached the member's inbox.

  An address is not sent a link if it is not a valid e-mail address, no account has it, the account is inactive, more than one account shares it, the mail server refuses or cannot be reached, or the e-mail backend does not accept the message. Each is reported on standard error as it happens, with the reason. The command carries on with the remaining addresses, then exits with an error listing those not sent. Any other error stops the run; before the traceback the command reports how many were sent, which address it was handling (that one may or may not have been sent) and which were not attempted. Repeated addresses are e-mailed once. `--dry-run` applies the same address and account checks and reports who would be e-mailed without sending anything; it also exits with an error if any address would be skipped.

## Administrator Member CSV

Both member CSV export paths include an `emergency_contacts` column containing a
JSON array. Each contact object contains `name`, `relationship`, `home_phone`,
`mobile_phone`, `preferred_contact_method`, `preferred_contact_details`, and
`address`. For example:

```json
[{"name":"Jane Doe","relationship":"Spouse","home_phone":"555-0100","mobile_phone":"","preferred_contact_method":"home_phone","preferred_contact_details":"Call after 5","address":""}]
```

The member import resource reads this column and replaces the member's
structured contacts with the listed contacts. An empty array (`[]`) removes all
structured contacts. CSV imports without the column leave existing structured
contacts unchanged. The legacy `emergency_contact` column remains available
for compatibility.

## Legacy Database Reference

### `members`
- Stores all member profile data in the legacy system.
- **Columns:** handle, first_name, last_name, email, join_date, status, etc.

### `bios`
- Stores member biographies as plain text.
- **Columns:** handle, biography_text, last_updated, etc.

### `badges_earned`
- Tracks which badges each member earned and when.
- **Columns:** handle, badge, earned_date

### `badge_link`
- Maps badge handles to external URLs (e.g., SSA badge links).
- **Columns:** handle, url

## Also See
- [README.md](README.md)
- [models.md](models.md)
- [decorators.md](decorators.md)
- [pipeline.md](pipeline.md)
- [views.md](views.md)
- [tests.md](tests.md)
- [forms.md](forms.md)
