# Mail-sync cutover validation runbook

Validates the live Postfix identity/ACL cutover and the multi-lock alias
publisher migration on a target host. Static review and CI cannot establish
these behaviors; run this checklist on a staging (or canary production) host
after deploying the `m2s-mail-sync` role (PR #1190 or later).

Components involved (from `roles/m2s-mail-sync/`):

| Component | Path / identifier |
| --- | --- |
| Sync publisher | `/opt/m2s-mail-sync/sync-aliases.py` (`m2s_sync_dir`) |
| Migration-aware launcher (cron, every minute) | `/opt/m2s-mail-sync/sync-aliases-launcher.sh` |
| Cron entry | "Sync M2S email aliases" (root) |
| Sync single-instance lock | `/run/lock/m2s-mail-sync.lock` (non-blocking `flock -n`) |
| Migration state lock | `/run/lock/m2s-mail-sync-migration-state.lock` (blocking `flock -x`) |
| Migration gate file | `/run/lock/m2s-mail-sync.migrating` (UUID token, lease `m2s_sync_migration_lease_seconds`, default 3600s) |
| Publication lock + boot ACL | `/run/lock/m2s-mail-map.lock`, restored via `/etc/tmpfiles.d/m2s-mail-map.conf` |
| Filter account | user/group `m2s-mail-filter` (`postfix_filter_user` / `postfix_filter_group`) |
| Virtual map read ACL | `setfacl -m g:m2s-mail-filter:r /etc/postfix/virtual` |
| Sync log | `/var/log/m2s-sync.log` (logrotate: `/etc/logrotate.d/m2s-sync`) |

Launcher lock order (see `templates/sync-aliases-launcher.sh.j2`): hold the
migration state lock exclusively, exit silently if the gate file is younger
than the lease (or delete it if stale), then take the sync lock non-blocking
and exit if a publisher is already running.

## 1. Startup (deploy-time)

- [ ] Run the mail playbook against the target host.
- [ ] Confirm the "Migrate the alias publisher and filter account safely"
      block completes without hitting its `rescue` path (no
      "Alias publisher migration failed" failure; scheduled sync stays
      installed in both outcomes).
- [ ] Verify the filter account and group exist and the primary group moved:
      `id m2s-mail-filter`
- [ ] Verify the filter group can read the virtual map:
      `getfacl /etc/postfix/virtual` (expect an ACL entry
      `group:m2s-mail-filter:r--`).
- [ ] Verify the publication lock and its boot ACL:
      `ls -l /run/lock/m2s-mail-map.lock` (root:postfix, 0660) and
      `getfacl /run/lock/m2s-mail-map.lock` (filter group `r--`).
- [ ] Confirm the cron entry fired at least once and
      `/var/log/m2s-sync.log` shows a completed run.

## 2. Post-reboot access

- [ ] Reboot the host.
- [ ] After boot, re-check the publication lock: systemd-tmpfiles must have
      re-applied `/etc/tmpfiles.d/m2s-mail-map.conf`
      (`getfacl /run/lock/m2s-mail-map.lock` again).
- [ ] Confirm the filter user still resolves its group membership and can
      read the map: `sudo -u m2s-mail-filter head -1 /etc/postfix/virtual`
      (no permission error).
- [ ] Confirm the scheduled launcher runs after boot: a new run appears in
      `/var/log/m2s-sync.log` within one minute of cron firing.

## 3. Concurrency (multi-lock publisher migration)

- [ ] With a cron-triggered sync in flight, start a second publisher
      (`/opt/m2s-mail-sync/sync-aliases.py`); the second run must exit
      immediately without writing (sync lock is `flock -n`).
- [ ] Simulate an in-progress migration by creating the gate file:
      `sudo sh -c 'echo test-token > /run/lock/m2s-mail-sync.migrating'`
      The next cron launch must exit silently (gate younger than the lease)
      with no new run in the log. Remove the gate afterwards.
- [ ] Optional lease-expiry check: set the gate file's mtime older than
      `m2s_sync_migration_lease_seconds` (`touch -d`), confirm the launcher
      deletes the stale gate and proceeds once.
- [ ] Confirm no interleaved writes: the routing/virtual maps change atomically
      and the sync log shows no overlapping run intervals.

## 4. Fresh and queued mail delivery

- [ ] Send a fresh mail to an existing alias; confirm it is forwarded and
      the sender receives no bounce.
- [ ] Send a fresh mail to a newly added alias; confirm the alias appears in
      the map after the next scheduled sync and delivery works.
- [ ] Validate deferred-message retry — the #1189 regression path. Note that
      holding the sync lock (`flock /run/lock/m2s-mail-sync.lock sleep 60`)
      only pauses the publisher; the pipe filter takes a shared lock on
      `/run/lock/m2s-mail-map.lock` and keeps delivering, so that does not
      defer anything. Instead, on staging, temporarily reproduce the filter
      failure: `sudo usermod -g postfix m2s-mail-filter`, then send mail to a
      test alias and confirm the message is actually deferred — it appears in
      `sudo postqueue -p` and the mail log shows the pipe transport refusing
      to start (`bad command startup -- throttling`). Re-run the mail
      playbook (the migration block restores the dedicated primary group),
      then confirm the deferred message is redelivered by the automatic
      queue retry — or force it with `sudo postqueue -f` — with no recurring
      throttling warnings.
- [ ] Send mail to a removed/inactive alias; confirm it bounces (or rejects)
      per policy, not silently delivered.
- [ ] Tail `/var/log/m2s-sync.log` and the Postfix mail log during all of the
      above; no ACL denials (`Permission denied`) should appear.

## Recording results

Note the host, playbook run date, and pass/fail per section. Any failure in
sections 2–4 blocks promotion of the cutover to remaining hosts; re-run the
playbook and re-validate before continuing the fleet rollout.
