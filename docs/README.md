# infrastructure-terra

Ansible deployment for Terra (Mountain Map): the tile origin (`terrain-platform` builds the releases; served with nginx
and `pmtiles serve`), the backend (PostGIS, migrations, feed workers, GlitchTip, Umami, backups), the API, the web app,
and monitoring from outside, on hosts hardened by the same runs. The latest state and what is left:
[handoff, 2026-10-21](handoff-2026-10-21.md).

| Document | About |
| --- | --- |
| [host-roles.md](host-roles.md) | the host base every host gets: SSH, firewall, Cloudflare, updates, CrowdSec; moving the VPS off root |
| [inventories.md](inventories.md) | rehearsal, staging and production; the names; what the user must decide before a first run |
| [terra-api.md](terra-api.md) | the API's role, Firebase, the database, the release mount |
| [terra-web.md](terra-web.md) | the web app on the host's nginx (the default until web hosting is decided) |
| [monitoring.md](monitoring.md) | Gatus and Beszel on a monitor host |
| [tiles-cdn.md](tiles-cdn.md) | the tiles behind Cloudflare: the Cache Rule, Tiered Cache, Cache Reserve, prewarming after a release, the origin benchmark (`pmtiles serve` or Martin) |
| [backups.md](backups.md) | the database's backups: the B2 steps for the user, the restore test |
| [postgres-upgrade.md](postgres-upgrade.md) | upgrading the backend's Postgres to a new major version (17 to 18): before, the run, after, going back |
| [rehearsal.md](rehearsal.md) | every local check, and the container rehearsal of the whole stack |
| [handoff-2026-10-03.md](handoff-2026-10-03.md), [handoff-2026-10-04.md](handoff-2026-10-04.md) | earlier notes |

## Controller and target

Run `make setup` with Python 3.12 on the controller, then `make deps` for the roles this repository composes (`requirements.yml`):

- `geerlingguy.docker` (Docker Engine, Compose plugin, `daemon.json`);
- `yourorg.shared_roles` from the private `antoni/roles` repository, pinned to a commit (it has no releases or tags, so the pin is a full commit hash from `main` on GitHub: `git ls-remote git@github.com:antoni/roles.git main`, not a local checkout's possibly stale `origin/main`); `reverse_proxy` there provides nginx and the certificates, and `mountain_tile_backend` (moved there for now) writes its own self-contained vhost on it. `make deps` clones it over SSH, so it needs your key. (The collection's namespace is still the template placeholder `yourorg` in its `galaxy.yml`.)

The target needs only Python 3.9+ and SSH access with sudo; everything else is installed by those roles. The checked-in `inventory/hosts.yml` has empty groups, so it selects no target; `inventory/staging.yml` and `inventory/production.yml` are placeholders for the environments ([inventories.md](inventories.md)). Create your private inventory from the example:

```sh
cp inventory/hosts.example.yml inventory/hosts.local.yml
# Fill in host/IP, SSH user, domain and the Let's Encrypt contact address.
.venv/bin/ansible-inventory -i inventory/hosts.local.yml --graph
.venv/bin/ansible tile_backend -i inventory/hosts.local.yml -m ping
```

`hosts.local.yml` is ignored by Git. Keep secrets in Ansible Vault or your SSH agent, rather than a committed inventory (for password-based SSH on a test host, read it from the environment: `ansible_password: "{{ lookup('env', 'VPS_PASSWORD') }}"`). Host-key checking remains enabled. Settings shared by all hosts (hardening, the Docker daemon options, the proxy's certificate mode) are in `inventory/group_vars/all/host.yml`; the tile origin's in `inventory/group_vars/tile_backend.yml`.

A complete host, from a fresh Debian or Ubuntu install:

```sh
.venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/tile_backend_host.yml \
  -e mountain_tile_backend_activate_release=<release id>
```

Make a release available on the host first (below). The first run hardens the host (`playbooks/host.yml`: [host-roles.md](host-roles.md)), installs Docker and the proxy, obtains the certificate and starts the origin; later runs change nothing unless something changed. `playbooks/site.yml` runs every host playbook in order.

## Checks

`make check test lint rehearse` is what CI runs (`.github/workflows/ci.yml` fetches the private roles with the `ROLES_REPO_TOKEN` secret, a fine-grained token with read access to `antoni/roles`, then runs `make setup deps check test` and the rehearsal). CI is not relied on for now: every check runs locally, and `make rehearse-host` and `make rehearse-stack` rehearse the host base and the whole stack in containers ([rehearsal.md](rehearsal.md)). `make lint` is `yamllint` and `ansible-lint` at the `production` profile and needs `make deps`. To test a real host, `tests/remote_rehearsal.py` and `tests/remote_security.py` (see their docstrings).

## Private deployment rehearsal

`make check test rehearse` exercises the real role locally against generated PNG
PMTiles, including a repeat run with zero changes, a second release, retained
old tile URLs and rollback. It binds a free loopback port, uses a separate Compose
project, needs no sudo, and removes its stack afterwards. CI runs the same checks.

For the first remote rehearsal, generate the same synthetic serving fixture:

```sh
.venv/bin/python tests/rehearsal.py --fixture-root /tmp/terra-test-releases \
  --release synthetic-rehearsal
```

Create `/opt/mountain_tile_backend/releases` on the target, then copy the entire
`synthetic-rehearsal` directory there. Use your configured project directory if
you override the default. The SSH user may need sudo-assisted copying for `/opt`.
Activate it:

```sh
.venv/bin/ansible-playbook -i inventory/hosts.local.yml \
  playbooks/mountain_tile_backend.yml \
  -e mountain_tile_backend_activate_release=synthetic-rehearsal \
  -e mountain_tile_backend_require_publishable=false
```

This fixture tests the serving contract; it is not a terrain-platform product
release. Keep the rehearsal private. With the default vhost setting, use an SSH
tunnel to reach the loopback-bound origin:

```sh
ssh -L 18090:127.0.0.1:8090 USER@HOST
curl -i http://127.0.0.1:18090/healthz
curl http://127.0.0.1:18090/api/capabilities
```

The role checks capabilities, versioned TileJSON and a real tile from every
archive. Also test the same paths through the configured host reverse proxy
before declaring the remote deployment verified.

## Remote rehearsal and security probes

With the prerequisites installed on a host (Docker, Compose, Python; installed by hand, the role does not do it)
and a private inventory, `tests/remote_rehearsal.py` runs the release lifecycle there (first deployment, a repeat
with zero changes, rejection of an invalid release, a switch with the old tile URLs still served, rollback), and
`tests/remote_security.py` probes the public path (redirects, TLS versions, path traversal, methods, tile edge cases,
cache headers). Both need `--host`/`--inventory`; see their docstrings. The probes list hardening gaps that are not
the role's to close (HSTS, rate limiting, a catch-all `default_server`) as GAP without failing the run.

## Terrain releases

Build a release with immutable asset URLs, using the actual origin and release ID:

```sh
# In ../terrain-platform:
make release VERSION=2026.10.0 PUBLIC_BASE=https://tiles.example.com/releases/2026.10.0
```

Copy the finished directory to the target's release root and run the playbook
with `-e mountain_tile_backend_activate_release=2026.10.0`. The default validator
requires `manifest.publishable: true`, so licence-blocked development releases
cannot be activated accidentally. The `/release/...` default used in local app
development is rejected for deployment.

The role verifies nested `pmtiles/<dataset>/<hash>.pmtiles`, then indexes them in
a shared `tile-store/<dataset>/<hash>.pmtiles`. Hard links avoid duplicate bytes
on the same filesystem; a cross-filesystem store copies once. Existing versions
are never overwritten and survive release removal. Do not edit deployed release
archives in place. Automatic pruning is deferred until a retention policy exists.

Rollback uses the same playbook with the previous release ID. Clearing the
activation variable preserves the existing `current` symlink.

The role itself lives in the shared roles repository for now (`antoni/roles`, `roles/mountain_tile_backend`, used here as
`yourorg.shared_roles.mountain_tile_backend`); `make deps` installs it. See its README there for settings and architecture.
The remote lifecycle and security probes have been run against a throwaway Debian 13 host with a self-signed
certificate. Let's Encrypt issuance, a real domain and Cloudflare remain to be checked.

## The terra backend

`playbooks/terra_backend_host.yml` puts the Mountain Map backend on a host of the `terra_backend` group: the host base
(`host.yml`: hardening, Docker, the shared nginx, CrowdSec), GlitchTip, terra's project in it (heartbeat monitors per feed
and the alert rule, set up by `playbooks/files/terra-glitchtip.py`), PostGIS with the migrations and the avalanche feed
workers (`terra_backend`), backups of that database (`terra_backend_backup`), Umami, and the API ([terra-api.md](terra-api.md)).
The roles come from the shared roles (antoni/roles, the commit pinned in `requirements.yml`) or Galaxy, except this
repository's own `roles/terra_api` and `roles/terra_web` (the shared repository is not edited from here; they may move
there later).

- **Settings** are in `inventory/group_vars/terra_backend/vars.yml`; **secrets** in `vault.yml` next to it, encrypted
  with ansible-vault, as `vault_*` variables that `vars.yml` refers to. The vault password is in
  `~/.config/infrastructure-terra/vault-password` (mode 600, never in git); keep a copy in your password manager:
  without it the vault can't be read. Edit with
  `ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password .venv/bin/ansible-vault edit inventory/group_vars/terra_backend/vault.yml`.
- **Images:** until CI publishes them, `docker save` archives in `.images/` (git-ignored), named after the tag
  (`terra-feed-workers-<tag>.tar.gz`); set the tags in `vars.yml`, and the role copies and loads what the host lacks.
- **Run:**
  ```sh
  make deps
  ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
    .venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/terra_backend_host.yml --check --diff   # then without --check
  ```
  Tags: the host base's (`host`, or `base`, `ssh`, `firewall`, `time`, `sysctl`, `logs`, `updates`, `docker`, `proxy`,
  `crowdsec`), `glitchtip`, `backend`, `backup`, `umami`, `api`. GlitchTip and Umami are opened over SSH tunnels
  (`ssh -L 8000:127.0.0.1:8000 -L 3000:127.0.0.1:3000 <host>`).
- **Backups** of the database (the avalanche bulletin archive, which the services don't all keep, and the API's users'
  data): a `pg_dump` every night into an encrypted Borg repository on the host, mirrored to Backblaze B2, and a weekly
  check that compares the mirror and restores the latest archive into a throwaway container to compare its row counts.
  **Off until the bucket exists** (`terra_backups_enabled: false`): [backups.md](backups.md) has the steps (an EU
  bucket, its lifecycle rule, a key, three vault values, the flag) and the restore test's commands. The Borg passphrase is
  already in the vault (`vault_terra_backend_backup_borg_passphrase`); keep a copy in your password manager too, since
  without it the backups can't be read. Failures go to the ntfy alert topic. Status:
  `/var/lib/terra-backend-backup/status/terra-backend` and `…/terra-backend-check` on the host.

## The web app and monitoring

`playbooks/terra_web_host.yml` serves the web app's build from the host's nginx with `/api` forwarded to the API
([terra-web.md](terra-web.md)); it is the default until the plan decides between that and Cloudflare Pages.
`playbooks/monitor.yml` puts Gatus and Beszel's hub on a monitor host and Beszel's agent on the others
([monitoring.md](monitoring.md)).
