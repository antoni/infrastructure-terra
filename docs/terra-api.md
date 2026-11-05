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

## The public-reads name

Decided 2026-11-05 (terra: `docs/db-performance.md`, step 9; the plan is `docs/future/06-database-and-gis-performance.md`,
section 5): the API's reads that carry no user data are also served on a second name that Cloudflare proxies and
caches, so the CDN absorbs the Conditions tab's load during a storm. Everything else stays on the direct name, which
Cloudflare never proxies (technical plan, "Hosting and data residency").

- **Off by default.** `terra_api_public_reads_domain` (role) is `""`; the inventory derives it from
  `terra_api_public_reads_enabled` (group_vars/all/host.yml, `false`; set per environment in `staging.yml`,
  `production.yml`): `reads.<domain>` in production, `staging-reads.<domain>` in staging (one level below the domain, for
  Cloudflare's free certificate). The name joins `reverse_proxy_certificates`, so the shared nginx obtains its
  certificate like the API's (HTTP-01 should pass through Cloudflare's proxy, untested until the zone exists; with
  `reverse_proxy_certificate_mode: manual` it uses the proxy's certificate, as the API's name does);
  `terra_api_public_reads_tls_certificate` can point at a Cloudflare Origin CA certificate instead.
- **What it serves**: `GET`, `HEAD` and `OPTIONS` (a CORS preflight, answered by nginx) of exactly `/api/capabilities`,
  `/api/bulletins`, `/api/bulletins/zones`, `/api/forecast/point`, `/api/search` and `/api/warnings` (the paths of terra's
  `openapi/openapi.yaml`). Every other path is 404 there: `/api/me` and everything under it, `/api/routes`, `/api/folders`,
  `/api/overlays`, billing, `/api/tiles/token`, `/api/rum`, the terrain queries, `/healthz`. Other methods are 405. Matched
  by exact `location =`; the API receives nginx's normalised path (`$uri`), never the raw request line, so dot segments
  or encoded slashes cannot reach another path.
- **Nothing of the user**: nginx sends the API no `Authorization` and no `Cookie`, and drops any `Set-Cookie` in the answer,
  so a cached answer can never belong to one user. No request body (1 KB limit).
- **Caching**: the API's own `Cache-Control` and `ETag` pass through unchanged; nginx adds none. The plan's values (step
  3, in the API since terra `0e8b777`): capabilities 30 s, bulletins 60 s, zones a day, forecast and search 300 s,
  warnings 60 s; an answer without `Cache-Control` is not cached by Cloudflare (the Cache Rule below). **Vary**: the API
  chooses the language from the `lang` query parameter, never `Accept-Language`, and Cloudflare's cache key holds the
  query string, so the only `Vary` is the shared nginx's `Accept-Encoding` (gzip); with `Access-Control-Allow-Origin: *`
  nothing varies by `Origin` either.
- **CORS**: `Access-Control-Allow-Origin: *` (`terra_api_public_reads_cors_origin`; `""` sends none, or one `https://`
  origin), `If-None-Match` allowed, `ETag` exposed, preflights kept a day. Safe: the data is public and no credentials
  are accepted.
- **The client's address**: the vhost includes the `cloudflare_real_ip` role's snippet
  (`/etc/nginx/cloudflare/real-ip.conf`: `set_real_ip_from` per Cloudflare range, `real_ip_header CF-Connecting-IP`)
  inside its own server only, never at http level, so the direct name never trusts that header. The role ships a pinned
  copy of Cloudflare's ranges and refreshes it daily from `https://www.cloudflare.com/ips-v4` and `ips-v6` (keeping the
  last good list when a download fails); `terra_backend_host.yml` runs it when the name is set (tag `cloudflare`), and the
  role refuses to write the vhost without the snippet. The API's own per-client limits read `X-Real-IP`, which is that
  address; nginx's limits (the same numbers as the direct name, zones of their own) and its log, and so CrowdSec, see
  it too.
- **Origin access: Cloudflare's ranges, not authenticated origin pulls.** A request whose address the real IP module
  did not replace (not from Cloudflare's ranges, or from them without `CF-Connecting-IP`) gets 403, except from the
  host itself (the role's smoke checks), the same rule as the tile origin's. The firewall cannot close 443 to the rest,
  since the direct name shares the host. Chosen over authenticated origin pulls (mTLS with Cloudflare's client
  certificate) because the answers are public anyway: getting around the CDN gains nothing but load, and the ranges are
  already kept on the host for the tiles; the one gap (another Cloudflare account pointing at our address) only reaches
  the same public data. Authenticated origin pulls are the upgrade if that changes: `ssl_client_certificate` with
  Cloudflare's origin-pull CA and `ssl_verify_client on` in this server, and "Authenticated Origin Pulls" on the zone.
- **TLS and headers** as on the direct name: HTTP redirected to HTTPS, TLS 1.2 and 1.3, HSTS, `nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`.
- **The clients find it in the capabilities**: with the name on, the role sets the API's `PUBLIC_READS_BASE` to
  `https://<name>` (unset otherwise), which the API announces as `publicReadsBase` in `/api/capabilities` (terra
  `0e8b777`). The web app then sends these reads there without credentials, falling back to the API's own address on an
  error; its build must allow the name in its Content-Security-Policy (`PUBLIC_READS_ORIGIN`), and `terra_web` refuses
  a build that does not (`terra_web_public_reads_origin`, from the same switch; docs/terra-web.md). The mobile apps owe
  the switch (terra's `docs/mobile-parity.md`).
- **Checks after deploying**: through nginx with the public name, `/api/capabilities` answers 200 and `/api/me`,
  `/api/routes` and `/healthz` 404.

**On Cloudflare, when the switch goes on** (the user's, with the domain): a proxied DNS record for the name; SSL/TLS mode
Full (strict); a Cache Rule for `hostname eq "reads.<domain>"`: eligible for cache, edge TTL "use the origin's
Cache-Control, bypass when absent", browser TTL "respect origin", the whole query string in the cache key (Cloudflare
does not cache JSON without such a rule); no Page Rule or Worker that adds cookies. HTTP/3 on for the zone. Then set
`terra_api_public_reads_enabled: true` for the environment and run the API's tag.

**Not here, and why**: user data (accounts, saved routes, folders, overlays, consents, purchases, exports) and the
signed tile tokens. The forecast's and warnings' `lat`/`lng` and search's `q` do pass Cloudflare: a point on the map and
a place name, with no account attached; the apps should round the forecast's point to the feed grid (it answers the
nearest polled point anyway), which also raises the cache's hit rate.

**Verified** (`make test`; `tests/test_terra_api_public_reads.py`, and `tests/test_terra_web_csp.py` for the web
build's policy check): `PUBLIC_READS_BASE` is in the API's environment only with the name on, and a web build whose
policy lacks the name is refused; both vhosts rendered by Ansible from the role's templates and defaults, in nginx 1.28 in a container, `nginx -t` clean, in front of a stand-in API that echoes what
reaches it. Through a network standing in for Cloudflare: the six paths answer with the client's address from
`CF-Connecting-IP` in `X-Real-IP` and `X-Forwarded-For` (spoofed values replaced), no `Authorization` or `Cookie`
forwarded, no `Set-Cookie` returned, `Cache-Control` and `ETag` unchanged, no `Vary: Accept-Language`; 404 for 31 other
paths (all of `openapi.yaml`'s user-data and other paths, `/healthz`, dot segments, encoded dots, double slashes); 405
for writes; the CORS preflight. Around Cloudflare (another network): 403, with or without the header; a Cloudflare
address without the header: 403; the host itself: 200. The direct name still serves `/api/me` with its token. HTTP
redirects to HTTPS.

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
| `terra_api_public_reads_domain` | `reads.<domain>` with `terra_api_public_reads_enabled` (off) | the public-reads name, `""` = off |
| `terra_api_public_reads_tls_certificate`, `..._key` | Let's Encrypt's, by the name | its certificate |
| `terra_api_public_reads_real_ip_snippet` | `/etc/nginx/cloudflare/real-ip.conf` | `cloudflare_real_ip`'s snippet |
| `terra_api_public_reads_cors_origin` | `*` | its `Access-Control-Allow-Origin`, `""` = none |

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
- sets each user's own settings from `terra_database_users` (`ALTER ROLE ... SET`, only those missing or different):
  `statement_timeout` 5 s for `terra_api`, 60 s and `synchronous_commit = local` for `terra_feeds` (a lost forecast is
  fetched again; the users' data stays fully durable); the owner has none. A setting removed from the inventory stays
  until `ALTER ROLE <user> RESET <name>`;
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
- **The public-reads name** is built and tested but off: it waits for the domain on Cloudflare (above). The web app
  uses it once the API announces it; Android and iOS do not yet. Turning it off again leaves its vhost file on the host: remove
  `<name>.conf` from `sites-enabled` and `sites-available` by hand.
