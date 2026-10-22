# The API (roles/terra_api)

The terra API (terra: `apps/api`, built with `apps/api/Dockerfile`) runs on a `terra_backend` host as one container,
deployed by `playbooks/terra_backend_host.yml` (tag `api`) after the database and the feed workers. The role is this
repository's own (`roles/terra_api`): the shared roles repository is not edited from here. It may move there later,
next to `terra_backend`.

## What it sets up

- **The container**: the image from `terra_api_image` (loaded from a `docker save` archive in `.images/` until CI
  publishes images to a registry), on `127.0.0.1:8081`, read-only, no capabilities, `no-new-privileges`, a memory and
  PID limit, Docker's `local` log driver with rotation. The image's own `HEALTHCHECK` (`/api -healthcheck`, since terra
  `b54b975`) marks it healthy; the role waits for that and for `/healthz` from the host.
- **The database**: it joins the terra backend's internal Compose network (`terra_backend_db`, no route out) and
  connects to `terra-backend-postgres:5432` as its own user, `terra_api` (below). Its own default network gives it the
  way out it needs (Firebase's public keys).
- **In the API itself**: `API_TRUST_PROXY=true`, so its per-client limits read the `X-Real-IP` the vhost sets (without it
  every client would share nginx's 127.0.0.1); `INVITE_ONLY=true` for the invite-only MVP (`terra_api_invite_only`);
  `API_READS_PER_MINUTE` and `API_WRITES_PER_MINUTE` left at the API's defaults unless `terra_api_reads_per_minute` and
  `terra_api_writes_per_minute` are set.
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
| `terra_api_image`, `terra_api_image_archives` | `terra-api:f7ae0497abbb`, its archive in `.images/` | the image, by tag or digest |
| `terra_api_database_url` | the `terra_api` user and its vault password | `postgres://terra_api:…@terra-backend-postgres:5432/terra` |
| `terra_api_networks` | `[terra_backend_db]` | networks to join |
| `terra_api_release_root` | `/opt/mountain_tile_backend/releases` | mounted read-only |
| `terra_api_domain` | the environment's (`group_vars/all/host.yml`, `staging.yml`, `production.yml`) | the vhost's name |
| `terra_api_firebase_project_id` | `terra_firebase_project_id` of the environment | required |
| `terra_api_firebase_credentials` | `vault_terra_api_firebase_credentials`, optional | the service account's JSON key |
| `terra_api_invite_only`, `terra_api_trust_proxy` | `true`, `true` | `INVITE_ONLY`, `API_TRUST_PROXY` |
| `terra_api_reads_per_minute`, `terra_api_writes_per_minute` | `""` (the API's defaults) | the API's own limits per client |
| `terra_api_telemetry_error_dsn` | unset | GlitchTip's public DSN for the apps' error reports, `https://` only (`TELEMETRY_ERROR_DSN`) |
| `terra_api_telemetry_error_sample_rate` | unset (the API's 1) | share of error reports sent, 0 to 1 |
| `terra_api_telemetry_performance_sample_rate` | unset (the API's 0) | share of page views whose real-user measurements the web app sends (`POST /api/rum`, one `rum` log line each), for readers who opted in; 0 to 1 |
| `terra_api_telemetry_min_level` | unset (the API's `info`) | the lowest level the apps keep in their logs: `debug`, `info`, `warning`, `error` |
| `terra_api_extra_env` | `{}` | more environment variables |
| `terra_api_rate_limit_*`, `terra_api_client_max_body_size` | defaults | the vhost's limits |

## Firebase

The API verifies Firebase ID tokens (`AUTH_PROVIDER=firebase`, `FIREBASE_PROJECT_ID`) with the project ID and Google's
public keys alone; since terra `b54b975` it starts without a service account. Deleting an account at Firebase (part of
`DELETE /api/me`, the erasure) needs one, and answers `accounts_unavailable` (503) until it is given. So each environment
needs:

1. a Firebase project (staging and production separately), its ID in `group_vars/staging.yml` or `production.yml` as
   `terra_firebase_project_id`;
2. before accounts can be erased, a service account key: Firebase console, Project settings, Service accounts, "Generate new private key" (a JSON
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
Without a key the role says what does not work and goes on. The Firebase Auth emulator
(`terra_api_firebase_auth_emulator_host`) is for tests only, behind `terra_api_allow_auth_emulator`.

## The database

terra's migration 00013 creates `terra_app`, a role without login that may read and write the data but not change the
schema. The API and the feed workers log in as users of their own that are members of it; the database's owner
(`terra`) runs only the migrations. `playbooks/tasks/database_users.yml` (in `terra_backend_host.yml`, after the backend
and before the API):

- checks that `terra_app` exists (the migrations of terra `b54b975` or later);
- for `terra_api` and `terra_feeds`: logs in with the password and checks the membership; when that fails, creates the
  user or sets its password, `NOSUPERUSER NOCREATEDB NOCREATEROLE`, and grants `terra_app` (the passwords go to psql on
  its standard input, never on a command line or in the log);
- gives the feed workers their user with `compose.override.yml` next to the backend's `compose.yml` (mode 0600): the
  shared `terra_backend` role gives every service the owner's `DATABASE_URL` and has no setting for another one
  (reported, docs/shared-role-issues.md). Compose reads the override by itself, the role's own runs included. On a
  host's first deploy the feed workers start as the owner and are recreated with their user right after.

**The user's action:** two passwords in the vault, letters, digits and `._~-`, at least 24 characters (for example
`openssl rand -base64 36 | tr '+/' '-_' | tr -d '='`):

```sh
ANSIBLE_VAULT_PASSWORD_FILE=~/.config/infrastructure-terra/vault-password \
  .venv/bin/ansible-vault edit inventory/group_vars/terra_backend/vault.yml
# vault_terra_api_database_password: ...
# vault_terra_feeds_database_password: ...
```

Without them the playbook stops and says so. A host whose migrations predate 00013 (the rehearsal VPS until terra's
rehearsal gate lets 00004-00013 out) sets `terra_database_users_enabled: false`, which keeps every service on the owner.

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
repeat run changes nothing. With terra `b54b975`: the API starts with the project ID alone (no service account, no
emulator), its container's health check reports healthy, the database's only client sessions are `terra_api` and
`terra_feeds`, and `terra_api` is refused `CREATE TABLE`. Sign-in itself is not covered (no Firebase project).

## Not done yet

- **Images from a registry**, with digests, instead of archives (finishing-plan.md, "CI/CD").
- **The analysis COGs** are read from the tile backend's release tree, which serves no COGs to the public
  (mountain_tile_backend blocks `analysis/`).
- **HTTP/3** for the API's vhost (phones on mobile networks): measure first.
- **Telemetry**: nothing is sampled until an inventory sets the `terra_api_telemetry_*` variables (the role refuses a
  non-https DSN, a rate outside 0 to 1, an unknown level). Real-user measurements need the observability backend that
  reads the API's `rum` log lines (finishing-plan.md: Grafana with Loki and Tempo, or SigNoz); error reports need
  GlitchTip's public name.
- **Routing** (`ROUTING_URL`, GraphHopper): not deployed; the API answers `routing_unavailable` without it.
