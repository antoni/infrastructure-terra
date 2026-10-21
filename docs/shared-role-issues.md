# Issues for antoni/roles

Found while wiring and rehearsing the shared roles here (2026-10-21), against `7fe9434`, and checked again against
`d8dd31d`, the latest commit on GitHub's `main` that evening and the pin since: all five are still there, in files that
did not change (the line numbers hold for both). `antoni/roles` has no releases or tags, so pins are full commit hashes
from GitHub's `main`. This repository does not edit `antoni/roles`; each issue says what the deployment does about it
meanwhile. File them there
(or hand this list to whoever works on that repository), and remove the workaround here when a fix is pinned.

## 1. terra_backend_backup expects `docker-compose.yml`; terra_backend writes `compose.yml`

- **Where:** `roles/terra_backend/tasks/configure.yml:14` writes `{{ terra_backend_project_dir }}/compose.yml`;
  `roles/terra_backend_backup/tasks/configure.yml:25` requires `{{ terra_backend_backup_project_dir }}/docker-compose.yml`
  as a regular file, and `templates/terra-backend-backup.sh.j2:237` checks for it again.
- **Effect:** with `terra_backend_backup_enabled: true` on a host deployed by `terra_backend`, the role stops ("Expected
  terra backend path is missing or has the wrong type"). The same at the previous pin (`9f2c9c9`): backups could never
  have been turned on.
- **Why a link or a second file is no fix:** the role refuses a symlink (`isreg`), and with two Compose files in one
  directory `docker compose` warns ("Found multiple config files"), which the backup script reads as part of the snapshot
  query's output and fails ("could not export a database snapshot").
- **Suggested fix:** the backup role accepts `compose.yaml`, `compose.yml`, `docker-compose.yaml` or `docker-compose.yml`
  (the names Compose looks for), or the two roles agree on one; its Molecule scenario deploys `terra_backend` first
  instead of a stand-in project.
- **Here meanwhile:** `playbooks/terra_backend_host.yml` gives the backup role a directory of its own named
  `terra_backend` (so Compose finds the same project) with copies of `compose.yml` (as `docker-compose.yml`) and `.env`,
  refreshed before the role runs (`terra_backend_backup_project_dir`).

## 2. ssh_hardening: `--check` fails on a host where the administrator does not exist yet

- **Where:** `roles/ssh_hardening/tasks/admins.yml:20`, "Install the administrators' keys" (`ansible.posix.authorized_key`
  with `user:` only).
- **Effect:** in check mode the user task reports it would create the account, then `authorized_key` fails: "Either user
  must exist or you must provide full path to key file in check mode". A first dry run on a fresh host stops there.
- **Suggested fix:** give the module `path: /home/<name>/.ssh/authorized_keys` (or the account's home from the user
  task's result), or skip the task in check mode for an account the run would create.
- **Here meanwhile:** a first dry run skips the tag (`--skip-tags ssh,crowdsec`; docs/host-roles.md, "Dry runs").

## 3. crowdsec: `--check` of a first install fails at the repository key's fingerprint

- **Where:** `roles/crowdsec/tasks/install.yml:38`, "Read the downloaded key's fingerprints": `gpg --show-keys` on
  `{{ crowdsec_apt_keyring }}.download`, with `check_mode: false`, after a download that check mode did not do.
- **Effect:** gpg exits 2 (no such file) and the dry run stops.
- **Suggested fix:** skip the fingerprint check (and what depends on it) in check mode when the download did not happen
  (`when: not ansible_check_mode or <download>.dest is file`), as the role's other first-install steps do.
- **Here meanwhile:** as issue 2.

## 4. mountain_tile_backend: `limit_req off;` when rate limiting is on

- **Where:** `roles/mountain_tile_backend/templates/nginx-vhost.conf.j2:97`, in `location = /healthz`, rendered with
  `mountain_tile_backend_rate_limit_enabled: true`.
- **Effect:** nginx has no `limit_req off` ("nginx: [emerg] invalid parameter "off"", checked with nginx 1.30.4); the vhost
  fails `nginx -t` and the reload. The option has never worked; its default is off, so nothing broke yet.
- **Suggested fix:** put `limit_req` and `limit_conn` in the locations that are limited (`/`, `/pmtiles/`, `/releases/`)
  instead of the server block, so `/healthz` needs no exemption (`roles/terra_api` in this repository does that), and
  render the vhost with the option on in the role's tests.
- **Here meanwhile:** the option stays off. Turning it on is only useful behind Cloudflare with real client addresses
  (`terra_tiles_behind_cloudflare`).

## 5. log_limits: `--check` expects logrotate to be installed already

- **Where:** `roles/log_limits/tasks/logrotate.yml:88`, "Check the logrotate configuration", runs `logrotate --debug` with
  `check_mode: false`.
- **Effect:** on a host without logrotate, check mode does not install it and the check fails (rc 2). Debian's server
  images have logrotate (priority "important"), so it shows only on minimal images.
- **Suggested fix:** skip the check in check mode when logrotate is not installed.
- **Here meanwhile:** the stand-in VPS has logrotate, like a real one.

## Requests (not bugs)

- **terra_backend: a database user per service.** `templates/env.j2:8` builds one `DATABASE_URL` from the owner's
  credentials and `templates/docker-compose.yml.j2:62,76` gives it to the migrations and the feed workers alike. terra's
  migration 00013 adds `terra_app` (data, not schema) for the services; the role could take
  `terra_backend_feed_workers_database_user` and `_password` (and create the user, a member of `terra_app`, after the
  migrations). Here meanwhile: `playbooks/tasks/database_users.yml` creates the users and sets the feed workers' URL in a
  `compose.override.yml`.
- **terra_backend_backup: the default counted tables.** `terra_backend_backup_counted_tables` lists the bulletin tables
  only; with the API in the same database the users' tables belong there too (`identity.users`, `library.routes`, ...).
  Here: set in `group_vars/terra_backend/vars.yml`.
