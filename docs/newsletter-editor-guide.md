# Newsletter Editor Guide

This guide covers day-to-day newsletter work (editorial workflow, PDF
replacement, summaries) and the archive cutover runbook for issue #1235.
Environment variables referenced here are documented in
[deployment-configuration-reference.md](deployment-configuration-reference.md).

## Who can do what

| Capability | Who |
|---|---|
| Manage the editorial workflow (add, edit, publish, unpublish, replace PDF, reorder) | Newsletter editors: superusers, webmasters, and members with a `PageMemberPermission` on the publication's anchor page |
| Configure publications (anchor page, display name, intro, masthead logo, enabled flag) | Webmasters and superusers only |
| Read published issues | Everyone who can access the anchor page and its parent pages |
| Preview drafts | Newsletter editors only (members get 403 on draft pages and PDFs) |

Newsletter management deliberately ignores the general CMS edit rights:
directors, secretaries, and holders of global CMS change permissions get
**nothing** here. Editor designation is the single, explicit
`PageMemberPermission` grant on the anchor page.

## Editorial workflow

All management screens live under `/newsletters/manage/` (the "Manage
newsletters" entry appears on the anchor page's CMS edit screen for
people who may manage the publication).

1. **Add an issue** — upload the PDF (must start with the `%PDF-` magic
   header), set year, month, edition label, publication day, headline,
   and summary. New issues are always **drafts**.
2. **Multiple editions per month** — adding an issue whose (year, month)
   already has editions shows a prompt with links to the existing editions
   and an explicit "add another edition" confirmation. Edition order is
   assigned by the server under a lock; submitted values are never trusted.
3. **Preview** — editors can open the draft issue page and stream its PDF
   before publishing; members cannot.
4. **Publish** — requires an attached PDF. Publishing stamps `published_by`
   and `published_at`. The landing page always shows the newest published
   issue, so importing historical issues can never displace the current one.
5. **Unpublish** — the issue returns to draft everywhere; the URL remains
   valid for editors.
6. **Reorder** — moves within the archive use a transactional,
   constraint-safe reorder.

Issue URLs are permanent: `/newsletters/issue/<pk>/` stays valid under
every metadata change, including a rename of the anchor page.

## Summaries

Summaries (and publication intros) are rich text but are sanitized
server-side on every save. Only paragraphs, line breaks, bold/italic,
bullet/numbered lists, links (with safe `rel`/`target`), headings
(`h1`–`h6`), `figure`/`figcaption`, and images survive; scripts, styles,
and any other markup are stripped. The editor offers exactly what survives
sanitization (its toolbar exposes bold/italic, lists, links, `h2`/`h3`,
and image upload).

**Uploaded images respect publication access.** Images inserted through
the image button upload to the publication's private storage through a
gated, editor-permission-checked endpoint (PNG, JPEG, GIF, WEBP; 5 MB
maximum), and are served back only to readers who pass the publication's
access rules. The image button is unavailable while *creating* a
publication (the publication's storage slot does not exist yet), and
uploading is disabled outright on the create form: the editor has no
upload URL, no automatic uploads, and no pasted/dropped images, so
pasting a screenshot cannot reach any endpoint. Save the publication
first, then insert images. Images embedded in an issue stay
fetchable by anyone with page access even if the issue is later set back
to draft or unpublished; issue status controls the issue itself, not the
stored images. This trade-off was reviewed and explicitly approved by the
project owner during PR #1376 review (Dec 2026). Uploads are additionally
capped by Pillow's decompression-bomb pixel-count guard.

**Third-party images are a separate disclosure.** An `http(s)` image on a
third-party host is fetched directly by each reader's browser, so that
host can learn the reader's IP address and roughly when they read the
issue. Uploaded images do not carry that disclosure; external ones do.

## Replacing a PDF and the recovery window

Replacing an issue's PDF is transactional: the new upload is validated and
stored under a fresh private name, the database row is swapped atomically,
and any failure leaves the old PDF serving. The replaced object is retired
to a recovery window of **30 days** (`RETIRED_PDF_RECOVERY_DAYS`); after
that, an operator deletes expired retired objects:

```
python manage.py purge_retired_newsletter_pdfs            # dry run
python manage.py purge_retired_newsletter_pdfs --apply    # deletes expired objects and rows
```

Retired objects retained from the legacy migration (legacy-retained, or
shared with other records) are **never** auto-deleted. Legacy GCS objects
are never deleted by the application, ever.

## Configuration UI (webmasters)

`/newsletters/manage/configure/` — choose the anchor page (one
publication per page, enforced by a one-to-one relation; PROTECT stops an
anchor page backing a publication from being deleted), display name,
sanitized intro content, an optional masthead logo (public media;
replacing or clearing it deletes the previous file), and the enabled flag.
**Disabling a publication** turns off the reader interface (readers see
the unavailable page), removes
the navbar entry, and switches the cutover redirects off (legacy CMS pages
resume serving); the management screens stay available to editors, who can
still upload and preview images there (readers keep seeing 404s for a
disabled publication's media). Nothing
is deleted; re-enabling needs no migration. Disabling is never a way to
reverse intentional privacy changes — the PDFs stay in private storage.

## Access and privacy rules

- Reader access follows the anchor page's access rules plus the full
  parent chain (a public page under a restricted parent stays restricted).
- Newsletter PDFs live only in genuinely private storage; there are no
  direct storage URLs, and every newsletter response the app returns
  directly (including redirects and PDF streams) carries
  `Cache-Control: private, no-store`. The raised 404s and 405s render
  through Django's default error handler without the header; they carry
  no newsletter content.
- Editor-uploaded images (issue summaries, publication intros) use the
  same private storage alias, keyed under their publication, and are
  delivered by a view that re-checks page access on every request — no
  direct storage URLs either. Publication logos are the exception: a
  masthead logo is branding and lives in public media.
- The service worker never caches responses for newsletter routes, and
  skips caching redirected navigations whose final URL is a newsletter
  route, so access-controlled content cannot survive in offline Cache
  Storage.

## Navbar entry

When at least one publication is enabled, a "Newsletter" link appears in
the navbar for all audiences, pointing at the first enabled publication's
landing page. It disappears automatically when no publication is enabled.

## Archive cutover runbook (issue #1235, PR 5)

The cutover moves the legacy newsletter CMS pages (landing, annual, and
decade slugs) onto the newsletter app using temporary 302 redirects. It is
opt-in per slug, reversible, and never modifies the legacy pages.

**No step below touches production without explicit approval.**

1. **Phase 0 inventory (read-only)** — run the inventory against the
   production dump and bucket listings; review duplicates, missing files,
   ambiguous dates, privacy conflicts, and public exposure of restricted
   content. Unresolved privacy conflicts block cutover for the affected
   content.
2. **Dry-run import** —
   `python manage.py import_legacy_newsletters --inventory <file> --reconciliation <file> --publication <pk>`
   (dry run by default). Review the report.
3. **Reconcile** — record reviewed decisions (corrections, resolutions,
   skips) in the reconciliation JSON; rerun the dry run until the report is
   clean. Reruns never duplicate records and never overwrite later editorial
   corrections.

   The import also enforces an **audience guard** in both the dry run and
   `--apply`: an imported issue publishes under the whole publication's
   audience (the app has no per-issue access control), so a record passes
   without review only when its legacy source audience is provably
   equal-or-narrower — every supplied provenance field (`cms_page_slug`
   and/or `cms_document_id`) resolves, and each source chain is fully
   public or nested inside the publication's own page chain. Unknown,
   unresolvable or conflicting provenance, and any other restricted
   source, are BLOCKED: importing could let readers who could not open
   the legacy source fetch the issue and its PDF directly, and
   sampling today's users cannot rule that out for future members or
   kiosk sessions. Resolve a block only after reviewing it, by recording
   `"audience_conflict": "resolved"` in the reconciliation entry
   (separate from `privacy_conflict`, which clears a different decision).
4. **Apply (approved)** —
   `python manage.py import_legacy_newsletters ... --batch <label> --apply`.
   The PDFs are *copied* into private storage with provenance rows; legacy
   objects are retained untouched.
5. **Validate** — spot-check landing, annual, decade, issue, and PDF URLs;
   confirm permissions and the no-store headers.
6. **Activate redirects** — set the mapping in the deployment inventory
   and redeploy with the standard playbook; never hand-edit the live
   Secret or env file. The mapping is a JSON object — example:

   ```json
   {
     "newsletter": {"publication": 1, "target": "landing"},
     "newsletter-annual-1995": {"publication": 1, "target": "year", "year": 1995},
     "newsletter-1990s": {"publication": 1, "target": "decade", "decade": 1990},
     "newsletter-archive": {"publication": 1, "target": "archive"}
   }
   ```

   Supply it through the supported, tenant-scoped variable — never
   through the generic extra-env pass-throughs (`gke_extra_env` /
   `m2s_extra_env_vars`), which render values verbatim and corrupt the
   JSON double quotes:

   - **GKE, multi-tenant**: `newsletter_cutover_redirects` on the
     matching entry of `gke_tenants` (legacy slugs belong to one club,
     so there is deliberately no global variable).
   - **GKE, single-tenant**: `gke_newsletter_cutover_redirects`.
   - **Single host**: `m2s_newsletter_cutover_redirects`.

   The deployment role serializes the dict with `tojson` into a properly
   quoted scalar, so the rendered `NEWSLETTER_CUTOVER_REDIRECTS`
   round-trips the exact mapping (render/parse tests guard this). When
   the variable is unset or empty, no entry is emitted at all and the
   app boots with no redirects — legacy pages keep serving. Apply the
   change by re-running the normal deployment (the gke-deploy role
   renders and applies the Secret; the m2s-app role renders the env
   file and restarts gunicorn); roll back the same way — remove the
   entry or the variable from the inventory and redeploy.

   Slugs and publication ids come from the inventory — nothing is hardcoded
   in the application. `manage.py check` reports malformed entries as
   `newsletters.E004`; a malformed entry, a missing publication, or a
   disabled publication falls back to serving the legacy page, never an
   error. Redirects are 302 with `private, no-store`, and every target
   re-checks page access on each request. A redirect also fires only for a
   requester who passes the legacy page's **own** access rules (page plus
   its full ancestor chain): a reader the legacy archive keeps out stays
   on the legacy path and gets its login redirect — the cutover never
   carries a reader past a restriction the legacy pages enforce.

### Revocation limits of imported issues (read before activating)

Unpublishing or restricting an issue **in the newsletter app** does
**not** revoke access to the retained legacy copies. The import *copies*
PDFs into private storage and never touches the legacy sources, so an
imported formerly-public issue stays reachable through two legacy paths
even after its app-side status changes:

1. **The legacy CMS page and its document endpoints** — these keep
   enforcing the *legacy page's own* access rules on every request,
   independently of the publication's enabled flag or the issue's status.
2. **The raw legacy storage object** — an object in the public media
   bucket keeps its direct object URL regardless of anything in the app.

**Never claim revocation for imported public sources**: unpublish, draft
status, and disabling the publication remove the issue from the
newsletter app only.

**Remediation policy** (explicit operator actions; the application never
deletes or alters the legacy archive, and historical objects are never
silently deleted):

- To revoke legacy CMS access, make the issue's legacy page private or
  role-restricted in the CMS UI. The page and its document endpoints
  gate on the new rules on the very next request, and the change is
  reversible by restoring the page's access settings.
- To revoke the raw object URL, an operator with bucket administration
  must remove public access to that specific object (for example, make
  the object non-public) as an explicit, approved, logged change.
- Decide and record revocation per affected source during the Phase 0
  inventory review, before redirects are activated; unresolved privacy
  conflicts block cutover for the affected content (step 1 above).

Before activating redirects, verify both sides (also in the checklist
below): still-public imported content keeps working through legacy URL →
redirect → app, and unpublished or restricted content is gated on the
app paths *and* on the legacy page's own rules.

### Rollback

- **Per slug or entirely**: remove the entry (or the whole variable) from
  the deployment inventory mapping (`newsletter_cutover_redirects` on the
  tenant, `gke_newsletter_cutover_redirects`, or
  `m2s_newsletter_cutover_redirects`) and redeploy with the standard
  playbook — never hand-edit the live Secret or env file. Legacy serving
  resumes; the app data is untouched.
- **Whole publication, immediately (no redeploy)**: disable it in the
  configuration UI — redirects switch off and legacy pages resume serving
  on the next request.
- **Bad import batch**:
  `python manage.py import_legacy_newsletters --rollback-batch <label> --apply`
  deletes only that batch's rows whose issues have no subsequent edits
  (edited ones are reported, not destroyed).

### Manual verification checklist (after activating redirects)

- [ ] The redirect mapping was set through the supported deployment
      inventory variable (tenant `newsletter_cutover_redirects`,
      `gke_newsletter_cutover_redirects`, or
      `m2s_newsletter_cutover_redirects`) and applied by the standard
      playbook — no hand-edited live Secret or env file.
- [ ] Legacy landing/annual/decade URLs return 302 to `/newsletters/...`
      with `Cache-Control: private, no-store`.
- [ ] Following a redirect as a member without page access lands on the
      login redirect, not content.
- [ ] Restricting a mapped legacy page (role the readers do not hold)
      keeps those readers on the legacy login redirect — the cutover does
      not fire for them — while a reader holding the role is redirected.
- [ ] Issue PDFs stream through the app (open/download links work on mobile).
- [ ] Service worker: no newsletter HTML gets cached — a legacy URL cached
      before the cutover is still retained (network-first never evicts
      existing entries), so confirm in DevTools → Application → Cache
      Storage that no `/cms/<legacy-slug>/` entry holds newsletter HTML;
      logsheet offline still works.
- [ ] Navbar "Newsletter" entry appears and links to the landing page.
- [ ] Disabling the publication removes the nav entry and restores legacy
      pages; re-enabling restores redirects.
- [ ] A still-public imported issue is reachable through its legacy URL →
      redirect → app content for the intended audience (link
      compatibility preserved).
- [ ] An unpublished or restricted issue is refused on the app paths, and
      its legacy page's own access rules gate the legacy paths — verified
      by restricting the legacy page (private plus a role the readers do
      not hold; private alone still admits active members) so those
      readers hit the login redirect on the page and its document
      endpoint, then restoring the page.

## Management commands summary

| Command | Purpose |
|---|---|
| `import_legacy_newsletters` | Inventory-driven archive import; dry-run default; audience guard (accepts only provably equal-or-narrower source audiences; blocks unknown, conflicting or restricted provenance until an `audience_conflict` decision resolves them); provenance + reconciliation + batch rollback (`--rollback-batch`) |
| `purge_retired_newsletter_pdfs` | Delete PDFs retired past the 30-day recovery window; dry-run default |
