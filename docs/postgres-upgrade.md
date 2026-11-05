# Upgrading the terra backend's Postgres to a new major version

The runbook for moving the terra backend's database from Postgres 17 to 18 (the user's decision of 2026-11-05: terra
`docs/db-performance.md`), and for any later major version. The shared role `terra_backend` does the work: its README,
"Upgrading Postgres to a new major version", describes every step. Not yet run on any host.

## What the role does

- It never starts a Postgres major version on a data directory of another one: with the 18 image pinned and a 17 data
  directory on the host, `terra_backend_host.yml` stops at the role's version check, before anything changes, with a
  message that names the switch.
- With `-e terra_backend_postgres_upgrade=true` it upgrades by dump and restore: it stops the backend's Compose project,
  dumps the 17 cluster (roles and database) with the old image in a container without a network, moves the old data
  directory aside (`/opt/terra_backend/postgres.pg17-<UTC time>`), restores into a new 18 cluster, compares every table's
  row count, and starts the backend on 18. The old data directory and the dumps
  (`/opt/terra_backend/upgrade/17-to-18-<UTC time>/`, root only) stay until removed by hand.
- If it fails, the old cluster is untouched and a rerun with the switch puts it back and starts over.

## Before

1. The shared roles pinned in `requirements.yml` must include the role's upgrade (the `terra_backend` commit "Postgres 18
   ..." of 2026-11-05 in `antoni/roles`): until it is pushed and the pin bumped (`make deps`), the pinned role still runs
   17 and none of this applies.
2. Pick a quiet hour: the API answers with errors from the start of the dump until the deploy finishes (minutes for a few
   gigabytes; the feed workers catch up on their next poll).
3. Check the host has the memory for the new settings (8 GB: `shared_buffers` 2GB in a 4g container;
   `inventory/group_vars/terra_backend/vars.yml`).
4. Check the last backup and its weekly restore test passed:
   `ssh <host> cat /var/lib/terra-backend-backup/status/terra-backend /var/lib/terra-backend-backup/status/terra-backend-check`.
   With backups on, the playbook also runs a backup right before the upgrade and stops if it fails.
5. Check there is room for a second copy of the database and a dump: `ssh <host> sudo du -sh /opt/terra_backend/postgres`
   and `df -h /opt/terra_backend`.

## The upgrade

```sh
ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
  .venv/bin/ansible-playbook -i inventory/<environment>.yml playbooks/terra_backend_host.yml --tags backend \
  -e terra_backend_postgres_upgrade=true
```

`--tags backend` runs GlitchTip's set-up, the backup before the upgrade, the role and the database users; the API keeps
running and reconnects by itself. The run ends with the role's message naming the kept old directory and the dumps.

## After

1. Check the database: `ssh <host> sudo docker exec terra_backend-postgres-1 psql -U terra -d terra -c 'SELECT version()'`
   says 18; the feed workers log `feed polled`
   (`sudo docker logs --since 10m terra_backend-feed-workers-1`); the API answers
   (`curl -s https://<api domain>/api/capabilities`), and a signed-in user's routes load.
2. Run the playbook once more without the switch: nothing changes (the versions agree).
3. Wait for the next nightly backup and the weekly check with its restore test (or start them:
   `sudo systemctl start terra-backend-backup.service terra-backend-backup-check.service`); both must pass.
4. Then remove the old data directory and the dumps, which hold every user's data and the password hashes:
   `sudo rm -rf /opt/terra_backend/postgres.pg17-<time> /opt/terra_backend/upgrade/17-to-18-<time>`.
5. Measure: the k6 suite before and after decides whether `io_uring` is tried (terra `docs/db-performance.md`).

## If it goes wrong

- **The run stopped during the upgrade**: the backend is stopped and the 17 cluster is untouched. Fix the cause (the
  error names the step) and run the same command again; it puts the 17 directory back and starts over. To go back to
  17 instead, run with `-e terra_backend_postgres_upgrade=true` and `terra_backend_postgres_image` set to the 17 pin
  (`postgis/postgis:17-3.5@sha256:01a6a70e41e6c4467c8f55f6063555ed72db2d6662cd0d571040d42eadaeb6f6`) in the group
  variables: the old directory comes back and 17 starts on it.
- **18 runs but something is wrong** after users have written to it: going back to 17 loses those writes unless they are
  restored by hand. Prefer fixing forward; otherwise stop the backend, restore the latest backup into a 17 cluster
  (`docs/backups.md`, the shared role's "Restoring the database") and pin 17.
