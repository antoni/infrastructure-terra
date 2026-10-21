# Backups of the terra backend's database

`terra_backend_backup` (shared roles) is wired into `playbooks/terra_backend_host.yml` (tag `backup`) and configured in
`inventory/group_vars/terra_backend/vars.yml`: a `pg_dump` of the whole database every night (03:41 UTC) into an
encrypted Borg repository on the host, mirrored to Backblaze B2, and a weekly check (Sunday 05:05 UTC) that compares the
mirror, runs `borg check` and restores the latest archive into a throwaway container to compare row counts. The database
holds the avalanche bulletin archive, which the warning services don't all keep, and, once the API has users, their
accounts and saved routes. Retention: 14 daily, 8 weekly, 12 monthly archives.

**It is off** (`terra_backups_enabled: false`) **until the bucket exists.** Everything else is ready: the variables, the
Borg passphrase (already in the vault, generated 2026-10-11), the restore test's table list (the bulletin tables and,
since 2026-10-21, `identity.users`, `identity.user_consents`, `library.folders`, `library.routes`, `library.tracks`,
`library.waypoints`, `billing.entitlements`).

**A workaround for the shared roles:** `terra_backend` writes `compose.yml`, `terra_backend_backup` requires
`docker-compose.yml` (both at the pinned commit, and at the one before: turning backups on would have failed). Two Compose
files in one directory make Compose warn into output the backup script parses, so the backup role reads a copy of the
project in a directory of its own, `/opt/terra_backend_backup/compose/terra_backend` (named like the deployment's, so
Compose finds the same containers), which `terra_backend_host.yml` refreshes on every run before the role
(`terra_backend_backup_project_dir`). [shared-role-issues.md](shared-role-issues.md), 1; remove it when the roles agree.

## What you need to do

1. **A Backblaze B2 account in the EU.** A B2 account's region is chosen when it is created and cannot change: sign up
   with the region "EU Central" (or open a second account for it if the existing one is in the US). User data stays in
   the EU (technical plan, "Hosting and data residency").
2. **A bucket** in that account: private, default encryption on (SSE-B2), Object Lock off. Any name, for example
   `terra-backend-backups-<random suffix>`.
3. **Its lifecycle rule** (Buckets → Lifecycle Settings → custom): rclone hides files instead of deleting them, and the
   hidden versions are the only rollback for the mirror; this keeps them 30 days:

   ```json
   [{"fileNamePrefix": "servers/", "daysFromHidingToDeleting": 30, "daysFromUploadingToHiding": null}]
   ```

4. **An application key** (App Keys → Add a New Application Key): access to that bucket only, "Read and Write", with
   "Allow List All Bucket Names" ticked (the role checks it can reach the bucket by listing buckets). Note the key ID and
   the key (shown once).
5. **The vault** (the passphrase is there already; add the three new values):

   ```sh
   ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
     .venv/bin/ansible-vault edit inventory/group_vars/terra_backend/vault.yml
   # vault_terra_backend_backup_b2_bucket: terra-backend-backups-...
   # vault_terra_backend_backup_b2_application_key_id: 00...
   # vault_terra_backend_backup_b2_application_key: K00...
   ```

   Keep copies of the Borg passphrase (`vault_terra_backend_backup_borg_passphrase`) and the vault password in your
   password manager: without the passphrase the backups cannot be read.
6. **Turn it on** for the environment: `terra_backups_enabled: true` in `inventory/group_vars/production.yml`, or, for the
   rehearsal VPS, in `hosts.local.yml` (under its host).
7. **Deploy and take the first backup:**

   ```sh
   ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
     .venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/terra_backend_host.yml --tags backup
   ssh <host> sudo systemctl start terra-backend-backup.service
   ssh <host> sudo cat /var/lib/terra-backend-backup/status/terra-backend      # state=success
   ```

8. **Run the restore test once** (the finishing plan's "run one restore on the host"):

   ```sh
   ssh <host> sudo /usr/local/sbin/terra-backend-backup-restore-test           # the latest archive; exit 0 = restored, counts match
   ssh <host> sudo systemctl start terra-backend-backup-check.service          # the whole weekly check
   ssh <host> sudo cat /var/lib/terra-backend-backup/status/terra-backend-check  # state=success, restore_test=success
   ```

   `terra-backend-backup-restore-test <archive>` tests an older archive (`sudo borg list /backup/terra_backend/borg`
   lists them; Borg asks for the passphrase, which is in `/etc/terra-backend-backup/borg-passphrase`).

Failures go to the ntfy topic `terra_backend_backup_ntfy_topic` (today the public `telomere-central` on ntfy.sh). Move it
to a private topic with credentials (`terra_backend_backup_ntfy_server`, `_username`, and `_password` from the vault) when
the alerts move off the public topic (finishing-plan.md, "Act on now", 4).

## Restoring the database for real

The role's README, "Restoring the database", has the steps: stop the timers, restore the Borg repository from B2 if the
host is gone (`rclone copy b2:<bucket>/servers/<host>/terra_backend /backup/terra_backend/borg`), run the restore test on
the chosen archive, extract its dump, stop the feed workers and the API (`docker compose --project-directory /opt/terra_api
stop`; the README's commands use `/opt/terra_backend`, the deployment's own directory), recreate the database from `template0`, `pg_restore`, start them again.

## Verified locally

`make rehearse-stack`, phase `backup` (docs/rehearsal.md): on the stand-in VPS with the stack deployed, the role with a
local directory standing in for B2 (an rclone alias in place of the `b2` remote, the only difference): one backup
(`state=success`), the weekly check (mirror compared, `borg check`, the latest archive restored with matching row counts
of every table above), and the restore test by hand (exit 0). Not covered: B2 itself, its lifecycle rule, and the key's
permissions.

## Still to decide

- How an account's erasure interacts with the archives (terra: `docs/plan-legal.md`): a deleted user stays in up to a
  year of monthly archives. Either a retention the privacy policy states, or shorter monthly retention.
- Backups of GlitchTip's and Umami's own databases: not covered (errors and visit counts; losing them is tolerable).
