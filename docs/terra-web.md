# The web app (roles/terra_web)

The plan leaves web hosting open: nginx on the host or Cloudflare Pages (terra: `docs/plan/finishing-plan.md`,
"Decisions only you can make"). **This is the nginx-on-the-host option, and the default until that is decided.**
`playbooks/terra_web_host.yml` runs the host base and `roles/terra_web` on the hosts of the `terra_web` group (in the
MVP the same host as the API). The role is this repository's own; it may move to the shared roles later.

## Why on the host for now

- `/api` stays on the web app's own origin: the app calls `/api/...` relative to the page (`apps/web/src/api/client.ts`,
  `baseUrl: "/"`), and nginx forwards it to the API on the same host. No CORS, and requests with user data go straight to
  the EU host, as the plan requires; the web app's name is not proxied by Cloudflare either.
- With Cloudflare Pages, the page would come from Cloudflare and `/api` would need either a Worker or a cross-origin
  call to the API's name (CORS in the API, and the app built with the API's URL). That is the change to make in terra
  if Pages is chosen.

## What it sets up

Under `/srv/terra-web`:

- `builds/<id>/`: one directory per build, the files as Vite wrote them, plus a `gzip -9` copy of every text file
  (`gzip_static`: smaller than nginx's on-the-fly level 5, and no CPU per request). `<id>` is the build's content hash
  (12 hex digits over every file) unless `terra_web_build_id` names it, so the same build always deploys to the same
  directory and a repeat run changes nothing.
- `current`: a relative link to the active build, switched with a rename, so a request sees the old build or the new
  one, never neither.
- `pool/assets/`, `pool/vendor/`: the hashed files of every kept build. A tab still running the previous build loads its
  lazy chunks (the locale's messages, the workers, the TV controls) after a deploy instead of a 404.
- The last `terra_web_keep_builds` (5) builds are kept, by when they were last activated; older builds and the hashed
  files only they had are removed.

The vhost (`terra_web_domain`: `<domain>` in production, `staging.<domain>` in staging):

| Path | Served | Cache-Control |
| --- | --- | --- |
| `/assets/…`, `/vendor/maplibre-gl@<version>/…` | from the pool, `.mjs` as JavaScript (the packaged `mime.types` has no `.mjs`, and module scripts need a JavaScript type) | `public, max-age=31536000, immutable` |
| `/sw.js` | the service worker | `no-cache` |
| `/api/…`, `/healthz` | forwarded to the API (keep-alive) | the API's |
| a missing path with an extension | 404, not the app | |
| every other path (`/`, `/{locale}/map`, old formats the app rewrites itself), `index.html`, the legal pages | the file, or `index.html` | `no-cache` (revalidated with the ETag, a 304 when unchanged) |

Also: HTTP to HTTPS, TLS 1.2 and 1.3, HSTS.

**Security headers come from the build.** Since terra `bdc8ed3` the build writes `security-headers.json` (header name to
value: a Content-Security-Policy, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`,
`Cross-Origin-Opener-Policy`). The role reads it from the build it deploys and the vhost sends exactly those on every
response (`add_header ... always`, in every location, `/api` included), next to the server's own HSTS and
`Cache-Control`; nothing of the policy is kept in the role, so a new build's policy goes live with it (the vhost is
rewritten and nginx reloaded in the same run). A build without the file gets `nosniff`, `X-Frame-Options: SAMEORIGIN`
and a referrer policy, with a warning. The role refuses a file with other than plain string values, or one that sets
`Cache-Control` or `Strict-Transport-Security`.

The checks after a deploy, through nginx: `/`, `/en/map` and `/pl/map` are the build's `index.html` with `no-cache`; a
hashed file is `immutable` and gzipped; a missing file is a 404; `/api/capabilities` reaches the API.

## The build

Made in terra, not here:

```sh
cd ../terra
pnpm install --frozen-lockfile
VITE_FIREBASE_API_KEY=... VITE_FIREBASE_AUTH_DOMAIN=... VITE_FIREBASE_PROJECT_ID=... pnpm --filter @terra/web build
```

The Firebase web config is read at build time (`apps/web/src/auth/firebase/config.ts`); without it the build has no
sign-in. So is `TILE_ORIGIN`: the tiles come from their own name (`https://tiles.<domain>`), which the build's
Content-Security-Policy must allow. The inventory names it (`terra_web_tile_origin`, from the environment's tile name),
and the role refuses a build whose policy does not allow it in `connect-src` and `img-src`, printing the command:

```sh
TILE_ORIGIN=https://tiles.<domain> VITE_FIREBASE_API_KEY=... VITE_FIREBASE_AUTH_DOMAIN=... VITE_FIREBASE_PROJECT_ID=... \
  pnpm --filter @terra/web build
```

With the API's public-reads name on (terra_api.md, "The public-reads name"), the app sends bulletins, zones,
forecasts, search and warnings to it, so its origin must be in the policy's `connect-src` too: build with
`PUBLIC_READS_ORIGIN=https://reads.<domain>`. The inventory names it (`terra_web_public_reads_origin`, empty while the
name is off) and the role refuses a build whose policy lacks it, printing the command (`tasks/csp.yml`, with the tile
check; `tests/test_terra_web_csp.py`).

The build is made in terra, not by Ansible (it needs terra's toolchain), so the inventory cannot pass the value to it
directly; the check makes a mismatch fail the deploy instead of the map. Each environment needs its own build (its own Firebase project). The web config is not a secret (it is in
every page), but it is per environment, so a build per environment, or the config fetched at run time, is a decision
for terra.

`terra_web_build_dir` defaults to `../terra/apps/web/dist` next to this repository; pass another with
`-e terra_web_build_dir=...`.

## Run

```sh
.venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/terra_web_host.yml --tags web
```

Rollback: deploy the previous build again (its directory is still there if it is among the kept ones; the run only
moves `current`).

## Verified

`make rehearse-stack` (docs/rehearsal.md), with terra's build of 2026-10-21: everything in the table above, from outside
the host through its firewall and nginx, and a repeat run with nothing changed.

## Open

- **Cloudflare Pages or this**: the user's decision. This role keeps the app on the EU host; Pages would put the page
  on Cloudflare and needs the API cross-origin.
- **Brotli**: `gzip_static` today. Debian has nginx's Brotli module (`libnginx-mod-http-brotli-static`); precompressed
  `.br` files would cut the JavaScript further. Measure the first view (terra's `e2e/web/bench/`) before and after.
- **HTTP/3** for the page and its assets: off with the rest (docs/host-roles.md).
- A web app manifest is still to come in terra (phase 2a); nginx serves whatever the build contains.
