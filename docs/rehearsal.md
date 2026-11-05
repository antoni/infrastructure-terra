# Local rehearsals

Nothing here is verified by CI for now (terra: `finishing-plan.md`, "Act on now", 2): every check runs on this machine.

| Command | What | Time |
| --- | --- | --- |
| `make check` | syntax of every playbook (`site.yml` imports them all), the staging and production inventories parse, whitespace | seconds |
| `make lint` | yamllint, ansible-lint at the production profile | under a minute |
| `make test` | the release validator's and pruner's unit tests; the API's public-reads vhost in nginx in a container (`tests/test_terra_api_public_reads.py`, needs Docker) | under a minute |
| `make rehearse` | the tile backend's release lifecycle against the role alone (`tests/rehearsal.py`) | about 2 minutes |
| `make rehearse-host` | the host base on a stand-in VPS (`tests/stack_rehearsal.py --phases host`) | about 25 minutes |
| `make rehearse-stack` | the whole stack on stand-in hosts (`tests/stack_rehearsal.py`) | about 60 minutes |

## The stand-in VPS

`tests/target/Dockerfile`: Debian 13 with systemd as PID 1, sshd with root allowed by key (as a provider hands a VPS
over), Python, and `logrotate`, which Debian's server images have. The script runs it privileged, with the cgroup tree
mounted and `/var/lib/docker` and `/var/lib/containerd` on volumes, so Docker runs inside it: the stack's containers, its UFW rules and its sshd
stay inside the container and never touch this machine (which runs services of its own). Ansible reaches it over SSH on
a loopback port, as it would a VPS. A second container from the same image is the monitor host, and a third serves
stand-in files (the warning service, Cloudflare's lists) to the others. Each is capped like a small VPS (the stack 2 GB
and 2 CPUs, the monitor 1 GB, the file server 256 MB), so a run leaves this machine room for its own services; run one
rehearsal at a time, and `--clean` after a `--keep`.

What differs from a real host, on purpose:

- `time_sync` refuses containers: the `time` tag is skipped. `sysctl_baseline` writes its file but applies nothing.
- The certificate is self-signed for `tiles.rehearsal.test`, `api.rehearsal.test`, `web.rehearsal.test` (manual
  certificate mode, as on the throwaway VPS); Let's Encrypt cannot reach a container.
- Secrets are stand-ins written into the rehearsal's inventory, never the vault; GlitchTip and Umami are left out
  (`terra_glitchtip_enabled`, `terra_umami_enabled`). The API starts with a Firebase project ID and no service account,
  as a deployment without the key would.
- The feed workers read a local stand-in provider (approved, publishing nothing: every bulletin is a 404, as before a
  season) instead of HZS, so no warning service is contacted. It has no zones: the feed workers take those only from an
  https base pinned to a commit (gitlab.com's EAWS repository), which a rehearsal does not reach.
- The release is the synthetic one `tests/rehearsal.py` makes, with the API's own terrain fixture added (terra:
  `apps/api/internal/terrain/testdata`, three small analysis COGs), so a terrain query reads a real COG.
- The containers fetch packages (Debian, Docker, CrowdSec) and images (PostGIS, nginx, go-pmtiles, Beszel, Gatus) from
  the internet, as a new VPS would.

## Phases of `tests/stack_rehearsal.py`

1. **host**: `host.yml` in check mode on the fresh host (without the `ssh` and `crowdsec` tags: docs/host-roles.md,
   "Dry runs"); a first run as root keeping root's key login; a run as the new administrator that removes it; a repeat
   with `changed=0`; check mode on the configured host with `changed=0`; the Cloudflare-only firewall refused on a host
   that serves the API. Then: the administrator logs in
   with the key and has sudo; root is refused even with its key; sshd offers only public keys; `sshd -T` has
   `permitrootlogin no`, `passwordauthentication no`, `allowusers terra-admin`; UFW denies incoming and routed traffic by
   default and allows exactly 22 (limited), 80 and 443; CrowdSec and its bouncer, nginx, Docker and sshd run; the
   kernel settings file, journald's limits and the update timer are there.
2. **stack**: a synthetic release copied to the host; `tile_backend_host.yml`, `terra_backend_host.yml` (PostGIS, the
   migrations, the feed workers, the API) and `terra_web_host.yml`; all three again with nothing changed. From outside
   the host (curl to its published ports, through UFW and nginx): the tile origin's health, capabilities and a tile; the
   API's health, the HTTP redirect, the active release's capabilities with HSTS and the inventory's telemetry settings,
   a real-user measurement (`POST /api/rum`) answered 204 and logged as one `rum` line, bulletins and zones read from PostGIS,
   the stand-in provider recorded by the feed workers with its fetch time, the database's client sessions only
   `terra_api` and `terra_feeds` (not the owner), `terra_api` refused `CREATE TABLE`, the API container healthy by its
   own health check, a terrain query whose elevation, slope and
   aspect match the fixture's (GDAL reading the COG through the read-only release mount), 401 for `/api/me`, 404 outside
   `/api/`; the web app's page with `no-cache`, the SPA fallback, a hashed file `immutable` and gzipped, MapLibre's
   `.mjs` as JavaScript, `sw.js` revalidated, a 404 for a missing file, `/api` through the web app, and on `/`, an app
   path, `sw.js` and `/api` exactly the build's security headers (its `security-headers.json`; the build is terra's
   with the rehearsal's tile origin added to its policy, as `TILE_ORIGIN` would). Then the unmodified build refused for
   its policy without the tile origin, a second web build (served, with its own policy; the first build's hashed files
   still served) and the first again (a rollback, its policy back).
3. **backup**: `terra_backend_backup` with an rclone alias to a local directory instead of B2; a backup, the weekly
   check with the restore test, the restore test by hand (docs/backups.md).
4. **cloudflare**: `terra_tiles_behind_cloudflare` with a stand-in for Cloudflare's lists that contains the rehearsal's
   network: a request through "Cloudflare" (with `CF-Connecting-IP`) is answered and logged with the client's address,
   a direct one refused (403), the API unaffected; then back to direct.
5. **monitor**: `monitor.yml` on the second container; Gatus's five checks of the stack pass; Beszel's hub answers.

```sh
.venv/bin/python -u tests/stack_rehearsal.py --phases host,stack --keep          # leave everything for a look
docker exec -it terra-rehearsal-stack bash
.venv/bin/python -u tests/stack_rehearsal.py --reuse --phases backup --keep       # run later phases on it again
.venv/bin/python tests/stack_rehearsal.py --clean                                 # then remove it
```

## Images and the web build

The stack phase needs terra's API, migrate and feed-worker images of one commit, at the tag of `terra_api_image` in
`inventory/group_vars/terra_backend/vars.yml` (the deployment's own migrate and feed-worker tags may lag behind it), as
`docker save` archives in `.images/` (the script saves them from this machine's Docker when an archive is missing), and
the web app's build. Build them from a clean export of a terra commit, so that uncommitted work in the checkout does not leak in:

```sh
rev=$(git -C ../terra rev-parse HEAD); tag=${rev:0:12}; src=$(mktemp -d)
git -C ../terra archive "$rev" | tar -x -C "$src"
for app in api migrate feed-workers; do
  docker build -f "$src/apps/$app/Dockerfile" --build-arg REVISION="$rev" -t "terra-$app:$tag" "$src"
done
# the web app: in terra, pnpm --filter @terra/web build (apps/web/dist), or pass --web-dist
```

then set that tag in `terra_api_image`. Last run: terra `b54b975`'s images, its web build of 2026-10-21 19:58 (with the headers file `bdc8ed3` committed), the shared roles at
`d8dd31d` (2026-10-21), every phase passing in 62 minutes. Then terra `f7ae049`'s images (2026-10-22): the host and stack phases passing in 47 minutes.
