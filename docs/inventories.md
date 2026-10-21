# Inventories: rehearsal, staging, production

The same playbooks deploy every environment; the inventory picks it.

| Inventory | Environment | Hosts |
| --- | --- | --- |
| `inventory/hosts.yml` (the default in `ansible.cfg`) | none | no host: a run without `-i` touches nothing |
| `inventory/hosts.local.yml` (private, git-ignored) | `rehearsal` | the throwaway VPS (tile backend, terra backend; add `terra_web` there to rehearse the web app) |
| `inventory/staging.yml` | `staging` | `staging-1`: a placeholder |
| `inventory/production.yml` | `production` | `prod-1` and `monitor-1`: placeholders |
| `.rehearsal-stack/inventory/` (made by `tests/stack_rehearsal.py`) | `rehearsal` | local containers |

```sh
.venv/bin/ansible-playbook -i inventory/staging.yml playbooks/site.yml --check --diff
```

## Groups

Each host is in the function groups of what it runs:

| Group | Playbook | Runs |
| --- | --- | --- |
| `tile_backend` | `tile_backend_host.yml` | the tile origin, Cloudflare's ranges |
| `terra_backend` | `terra_backend_host.yml` | PostGIS, migrations, feed workers, GlitchTip, Umami, backups, the API |
| `terra_web` | `terra_web_host.yml` | the web app |
| `monitor` | `monitor.yml` | Beszel's hub, Gatus (and the agents on the other groups' hosts) |

Every host also gets the host base (`host.yml`). `site.yml` runs all four in order.

In `staging.yml` and `production.yml` the function groups are children of the environment's group (`staging`,
`production`), so `group_vars/staging.yml` and `group_vars/production.yml` apply to every host of the environment. The
two files hold only what differs between environments: the names, the Firebase project, whether the tiles are behind
Cloudflare, whether backups run. **Environment values must stay in those files, never in a function group's**
(`tile_backend.yml`, `terra_backend/vars.yml`, ...): a child group's variables win over its parent's, so a value set
there would override every environment. Function groups refer to environment values instead, as
`terra_backend_backup_enabled: "{{ terra_backups_enabled }}"` does.

## Names

The product's domain is not decided. Every name derives from `terra_domain`:

| | Production | Staging | Behind Cloudflare |
| --- | --- | --- | --- |
| tiles | `tiles.<domain>` | `staging-tiles.<domain>` | yes, once the zone is there (`terra_tiles_behind_cloudflare`) |
| API | `api.<domain>` | `staging-api.<domain>` | never (user data goes straight to the EU host) |
| web app | `<domain>` | `staging.<domain>` | no while it calls `/api` on its own origin (docs/terra-web.md) |

Staging's names are one level below the domain, not `tiles.staging.<domain>`: Cloudflare's free certificate covers
`*.<domain>` only. Both files say `REPLACE_WITH_DOMAIN.example`, and `host.yml` refuses to ask Let's Encrypt for such
placeholder names.

## Before the first run of staging or production

The user's decisions and actions, none of which can be done from here:

1. **The domain** (the product name): set `terra_domain` in both files. DNS: A (and AAAA) records for every name to the
   host; the tiles' name proxied through Cloudflare (orange cloud) with a Cache Rule for `/tiles/` and `/releases/`, the
   API's and the web app's not proxied (grey cloud).
2. **The hosts**: one or two, which provider, an EU data centre confirmed. Replace `REPLACE_WITH_*` in the inventory:
   the address, the administrator's user name, and `ssh_hardening_admins` with the public keys (here or in
   `host_vars/<host>.yml`), `reverse_proxy_email` for Let's Encrypt. A monitor host with another provider or region.
3. **Firebase**: a project per environment, its ID in `terra_firebase_project_id`; the service account's key in the vault
   before accounts can be erased (docs/terra-api.md, "Firebase").
4. **The services' database passwords**: `vault_terra_api_database_password` and `vault_terra_feeds_database_password`
   (docs/terra-api.md, "The database").
5. **Backups**: the B2 bucket and key (docs/backups.md), then `terra_backups_enabled: true` in `production.yml`.
6. **Monitoring**: the monitor host's vault file (docs/monitoring.md).
7. **Secrets per environment**: `inventory/group_vars/terra_backend/vault.yml` holds the rehearsal VPS's secrets
   (database, GlitchTip, Umami passwords, the Borg passphrase) and, being a function group's file, would win over any
   environment's. Before staging or production get theirs:
   1. in `hosts.local.yml`, put the VPS's groups under a `rehearsal` group (as `staging.yml` does with `staging`);
   2. move `terra_backend/vault.yml` to `inventory/group_vars/rehearsal/vault.yml` (`git mv`; the content stays encrypted);
   3. create `inventory/group_vars/staging/vault.yml` and `inventory/group_vars/production/vault.yml` with the same
      `vault_*` names and new values (`ansible-vault create`), and move `staging.yml` and `production.yml` next to them as
      `staging/vars.yml` and `production/vars.yml`.

   A separate vault password per environment is possible (`--vault-id production@prompt`).

## The rehearsal VPS

`hosts.local.yml` stays the rehearsal: `terra_environment` is `rehearsal` by default (`group_vars/all/host.yml`), and its
host sets `mountain_tile_backend_domain` itself. To run the new playbooks there it also needs `ssh_hardening_admins` and
the API's and web app's names (`terra_api_domain`, `terra_web_domain`), and the move off root (docs/host-roles.md,
"Moving a host that is still reached as root").
