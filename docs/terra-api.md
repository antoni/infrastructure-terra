# The API (roles/terra_api)

The terra API (terra: `apps/api`, built with `apps/api/Dockerfile`) runs on a `terra_backend` host as one container,
deployed by `playbooks/terra_backend_host.yml` (tag `api`) after the database and the feed workers. The role is this
repository's own (`roles/terra_api`): the shared roles repository is not edited from here. It may move there later,
next to `terra_backend`.

## What it sets up

- **The container**: the image from `terra_api_image` (loaded from a `docker save` archive in `.images/` until CI
  publishes images to a registry), on `127.0.0.1:8081`, read-only, no capabilities, `no-new-privileges`, a memory and
  PID limit, Docker's `local` log driver with rotation. The image has no shell, so the role checks `/healthz` from the
  host instead of a container health check.
- **The database**: it joins the terra backend's internal Compose network (`terra_backend_db`, no route out) and
  connects to `terra-backend-postgres:5432` with `DATABASE_URL` built from the backend's settings and the vault's
  database password. Its own default network gives it the way out it needs (Firebase's public keys).
- **The release**: the tile backend's release tree (`/opt/mountain_tile_backend/releases`) is mounted read-only at
  `/srv/releases`; `CAPABILITIES_FILE` is `/srv/releases/current/capabilities.json`. The `current` link is relative, so it
  resolves inside the container, and a release switch reaches the API without a restart (it reads the file per request).
  The terrain queries read `manifest.json` and the analysis COGs next to it. The API therefore needs the tile backend's
  release on the same host; a separate API host would need the release copied there too (not done).
- **The vhost**: its own name (`terra_api_domain`, `api.<domain>` in production, `staging-api.<domain>` in staging), not
  proxied by Cloudflare, on the shared nginx: HTTP redirected to HTTPS, TLS 1.2 and 1.3, HSTS, `nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, a 10 MB body limit (route imports), keep-alive to the
  container, a per-client limit on `/api/` (20 requests a second, bursts of 100, 50 connections; 429 when exceeded), no
  limit and no access log on `/healthz`, and a 404 for everything outside `/api/` and `/healthz`.
- **Checks**: `/healthz` on loopback and through nginx (204), `/api/capabilities` on loopback and through nginx (the
  active release, with the security headers).

## Variables

All in `roles/terra_api/defaults/main.yml`; the deployment's values in `inventory/group_vars/terra_backend/vars.yml`.

| Variable | Here | Meaning |
| --- | --- | --- |
| `terra_api_image`, `terra_api_image_archives` | `terra-api:b1feec075215`, its archive in `.images/` | the image, by tag or digest |
| `terra_api_database_url` | from `terra_backend_postgres_*` and the vault | `postgres://…@terra-backend-postgres:5432/terra` |
| `terra_api_networks` | `[terra_backend_db]` | networks to join |
| `terra_api_release_root` | `/opt/mountain_tile_backend/releases` | mounted read-only |
| `terra_api_domain` | the environment's (`group_vars/all/host.yml`, `staging.yml`, `production.yml`) | the vhost's name |
| `terra_api_firebase_project_id` | `terra_firebase_project_id` of the environment | required |
| `terra_api_firebase_credentials` | `vault_terra_api_firebase_credentials` | the service account's JSON key |
| `terra_api_telemetry_*` | empty | what `/api/capabilities` tells the apps about error reports and sampling |
| `terra_api_extra_env` | `{}` | more environment variables |
| `terra_api_rate_limit_*`, `terra_api_client_max_body_size` | defaults | the vhost's limits |

## Firebase

The API verifies Firebase ID tokens (`AUTH_PROVIDER=firebase`, `FIREBASE_PROJECT_ID`). The Firebase Admin SDK for Go
will not start without Google credentials, even though verifying a token only needs the project's public keys ("google:
could not find default credentials", checked 2026-10-21 with the image), and deleting an account (`DELETE /api/me`)
needs them anyway. So each environment needs:

1. a Firebase project (staging and production separately), its ID in `group_vars/staging.yml` or `production.yml` as
   `terra_firebase_project_id`;
2. a service account key: Firebase console, Project settings, Service accounts, "Generate new private key" (a JSON
   file). Put the whole JSON in the vault:

   ```sh
   ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
     .venv/bin/ansible-vault edit inventory/group_vars/terra_backend/vault.yml
   # add:
   # vault_terra_api_firebase_credentials: |
   #   {"type": "service_account", "project_id": "...", ...}
   ```

   With staging and production on separate hosts and projects, the key differs per environment: keep one variable per
   environment in the vault (`vault_terra_api_firebase_credentials_staging`, `..._production`) and point
   `terra_api_firebase_credentials` at the right one in the environment's group variables.

The role writes the key to `/opt/terra_api/secrets/firebase-service-account.json` (root and the container's group only,
0440), mounts it read-only and names it with `GOOGLE_APPLICATION_CREDENTIALS`; a changed key restarts the container.
The role refuses to run without a key, except with the Firebase Auth emulator (`terra_api_firebase_auth_emulator_host`,
for the local rehearsal only, behind `terra_api_allow_auth_emulator`).

## Run

```sh
ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
  .venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/terra_backend_host.yml --tags api
```

A new image: build it in terra (`docker build -f apps/api/Dockerfile --build-arg REVISION=$(git rev-parse HEAD) -t
terra-api:<12 hex of the commit> .`), `docker save terra-api:<tag> | gzip > .images/terra-api-<tag>.tar.gz`, set the tag
in `vars.yml`, run the tag. Rollback: the previous tag (its image stays on the host).

## Verified

`make rehearse-stack` (docs/rehearsal.md): on the stand-in VPS, with the migrations and feed workers of the same terra
commit, the API answers `/healthz` (204) and `/api/capabilities` (the release, with its telemetry settings and HSTS)
through its vhost from outside the host and its firewall, reads bulletins and zones from PostGIS over the database's
network, answers a terrain query with the fixture's elevation, slope and aspect (GDAL reading the COG through the
read-only release mount and the relative `current` link), 401 to `/api/me` without a token and 404 outside `/api/`; a
repeat run changes nothing. Sign-in itself is not covered (no Firebase project, the emulator's address only).

## Not done yet

- **A database role of its own.** The API connects as the database's owner (`terra`). A role with only the grants it
  needs (no DDL) belongs in terra's migrations; then `terra_api_database_user` and a second password in the vault.
- **Images from a registry**, with digests, instead of archives (finishing-plan.md, "CI/CD").
- **The analysis COGs** are read from the tile backend's release tree, which serves no COGs to the public
  (mountain_tile_backend blocks `analysis/`).
- **HTTP/3** for the API's vhost (phones on mobile networks): measure first.
- **GlitchTip's DSN for the apps** (`terra_api_telemetry_error_dsn`): GlitchTip has no public name yet.
