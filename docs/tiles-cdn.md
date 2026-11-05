# Tiles behind Cloudflare: cache rules, tiered cache, prewarming, the origin

The tile hostname is the only one Cloudflare proxies (the API and the web app go straight to the EU host,
[host-roles.md](host-roles.md)). The origin is `mountain_tile_backend` (the shared roles): nginx in a container
in front of a tile server (Martin since 2026-11-05, section 5; `pmtiles serve` before), behind the host's nginx. Every tile URL carries its archive's content hash
(`/tiles/<dataset>/<hash>/{z}/{x}/{y}.<ext>`) and is answered with
`Cache-Control: public, max-age=31536000, immutable`; `capabilities.json`, styles and TileJSON under `current`
get `max-age=300`; `/releases/<id>/...` is immutable. Those headers are the contract this page builds on: the
CDN respects them, it never sets its own lifetimes.

Terra's plan: technical plan, "Serving and delivery" and "CDN plan and cost"; the performance targets (tile time
to first byte p95 ≤ 50 ms in Europe, hit ratio ≥ 95 %) in terra's `docs/future/06-database-and-gis-performance.md`,
"Tiles", and its status in terra's `docs/db-performance.md`.

**Nothing on this page is applied yet.** The domain is not on Cloudflare; this is the configuration to set when
it is, in the order below. The API calls are given for reference and have not been run.

## 1. The Cache Rule

Cloudflare caches by file extension by default. `.png`, `.webp` and `.jpg` are on its
[default list](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/), but `.mvt`, `.pbf`,
`.mlt` and JSON are not, so without a rule every vector tile goes to the origin. One rule makes the whole tile
and release surface eligible and leaves the lifetime to the origin.

Dashboard → the zone → Caching → Cache Rules → Create rule:

| Field | Value |
| --- | --- |
| Rule name | `tiles: cache by the origin's headers` |
| When incoming requests match (expression) | see below |
| Cache eligibility | Eligible for cache |
| Edge TTL | Use cache-control header if present, bypass cache if not |
| Browser TTL | Respect origin TTL |
| Cache key | Query string: ignore (exclude all) |
| Serve stale content while revalidating | on (default) |
| Respect strong ETags | on |

```
(http.host eq "tiles.example.org" and (
  (starts_with(http.request.uri.path, "/tiles/")
     and http.request.uri.path.extension in {"mvt" "pbf" "mlt" "webp" "png" "jpg" "avif"})
  or starts_with(http.request.uri.path, "/releases/")
  or starts_with(http.request.uri.path, "/styles/")
  or starts_with(http.request.uri.path, "/tilejson/")
  or starts_with(http.request.uri.path, "/glyphs/")
  or starts_with(http.request.uri.path, "/sprites/")
  or http.request.uri.path in {"/api/capabilities" "/capabilities.json" "/manifest.json"}
))
```

Why each setting:

- **Edge TTL from the origin.** Tiles get a year because their URLs change when their bytes do; the aliases into
  `current` get five minutes so a release switch shows within five minutes without a purge. A rule TTL would break
  one or the other. A response without `Cache-Control` (an error page, say) is not cached.
- **Query string ignored.** No tile or release URL uses one; a client adding `?x=random` would otherwise get a
  fresh cache key per request and reach the origin every time (a cheap way to load it).
- **`/pmtiles/` stays out.** Whole archives (gigabytes) and byte-range reads of them are for tooling; files over
  512 MB are never cached on non-Enterprise plans anyway, and caching ranges of moving `current` archives is wrong.
- **`/healthz` stays out**: it must reach the origin.
- **Empty tiles.** The tile server answers 204 for a tile the archive lacks, with the immutable header from the
  container nginx; Cloudflare caches 204 when the origin's headers allow it, so the edges of a region are cached
  too. Check `CF-Cache-Status: HIT` on a 204 after the set-up.
- **Content-Length**: the origin sends it on every tile (checked by the benchmark below). Cache Reserve (section 3)
  keeps only responses that have it.

For reference, the same rule through the API (Rulesets, the `http_request_cache_settings` phase; replaces the
phase's rules, so read them first with a GET on the same path):

```sh
curl -X PUT "https://api.cloudflare.com/client/v4/zones/$ZONE_ID/rulesets/phases/http_request_cache_settings/entrypoint" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H "Content-Type: application/json" --data '{
  "rules": [{
    "description": "tiles: cache by the origin'"'"'s headers",
    "expression": "<the expression above, on one line>",
    "action": "set_cache_settings",
    "action_parameters": {
      "cache": true,
      "edge_ttl": {"mode": "respect_origin"},
      "browser_ttl": {"mode": "respect_origin"},
      "serve_stale": {"disable_stale_while_updating": false},
      "respect_strong_etags": true,
      "cache_key": {"custom_key": {"query_string": {"exclude": {"all": true}}}}
    }
  }]
}'
```

The token needs `Zone → Cache Rules → Edit` on this zone only.

## 2. Tiered Cache

Without it every Cloudflare data centre that misses asks the origin; with Smart Tiered Cache the misses go to one
upper-tier data centre near the origin first, so a tile is fetched from the EU host about once, not once per
data centre. It is free on every plan.

Dashboard → the zone → Caching → Tiered Cache → Smart Tiered Caching Topology: on. API:

```sh
curl -X PATCH "https://api.cloudflare.com/client/v4/zones/$ZONE_ID/argo/tiered_caching" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H "Content-Type: application/json" --data '{"value":"on"}'
curl -X PATCH "https://api.cloudflare.com/client/v4/zones/$ZONE_ID/cache/tiered_cache_smart_topology_enable" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H "Content-Type: application/json" --data '{"value":"on"}'
```

## 3. Cache Reserve (a decision for the user)

Edge caches evict tiles nobody asked for lately; the long tail of zoom 13-16 terrain tiles over a whole region is
exactly that. Cache Reserve keeps cacheable responses (a TTL of at least 10 hours and a `Content-Length`) in R2
behind the upper tier, so an evicted tile comes back from Cloudflare instead of the origin. Our tiles qualify.

It is **a paid add-on**, billed separately by use (storage per GB-month and per million reads and writes, at
R2-like prices; check the current price list, and which plans can add it, before switching it on). For the MVP's invited testers the
free plan with Tiered Cache is enough; switch Cache Reserve on when the hit ratio stays under the 95 % target, or
together with the move to R2 before the public beta (when the tiles are in R2 anyway and it adds little). Not
configured until the user decides. API, when decided:

```sh
curl -X PATCH "https://api.cloudflare.com/client/v4/zones/$ZONE_ID/cache/cache_reserve" \
  -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" -H "Content-Type: application/json" --data '{"value":"on"}'
```

## 4. Prewarming after a release

`playbooks/files/prewarm_tiles.py` requests zooms 6-12 of every region's bounding box for every free dataset
through the public hostname, so the first visitor after a release finds them cached. It reads the release's own
capabilities (regions and datasets) and each dataset's TileJSON (URL template, zoom range, bounds); a dataset
from zoom 11 gets 11 and 12, premium datasets are skipped (not cached publicly), a tile two regions share is asked
for once. Standard library only, so it runs anywhere with Python 3.

```sh
make prewarm BASE_URL=https://tiles.example.org ARGS=--dry-run        # what it would request
make prewarm BASE_URL=https://tiles.example.org ARGS="--concurrency 32"
```

Run it once `current` has moved, from a machine in the EU (Cloudflare fills the data centre the requests land
in, plus the upper tier with Tiered Cache on). The summary gives the tiles per dataset and zoom, the statuses,
the `CF-Cache-Status` counts (all `MISS` the first time, `HIT` on a second run when the rule works), p50 and
p95, and every failure; the exit status is 1 if any tile failed (a 204 or 404 for a tile an archive lacks is
fine). For the Tatras release of 2026-10-21 (six datasets) that is 964 tiles. Tested by `tests/test_prewarm.py` against
a small local server.

## 5. The origin benchmark: `pmtiles serve` or Martin

**Decision (2026-11-05): Martin.** The user's rule was to switch only if Martin is measurably faster, p95 at load,
on this machine. It is: with the tile servers loaded directly, and behind the role's container nginx once that
keeps its connections to the server open, Martin's *worst* p95 was below `pmtiles serve`'s *best* in every pair of
runs, at under half the CPU and about twice the throughput ceiling. The role switched (shared roles,
`mountain_tile_backend_tile_server: martin`, `pmtiles` kept as the other value), and its container nginx now keeps
connections to the tile server open. That change is a local commit of the shared roles: this repository's pin
(`requirements.yml`, a commit on GitHub's main) moves only once it is pushed, and until then `make deps` installs
the role with `pmtiles serve`.

**Set-up.** `tests/tile_origin_bench.py` (run it with `make bench-tiles`, below). Same host, same archives (the
Tatras release `dev-2026.10.21-2` of terrain-platform, mounted read-only: elevation 3.9 GB, aspect 833 MB, slope
497 MB, slope classes 277 MB, contours 39 MB, base 24 MB), the role's own container nginx config and container
limits (640 MB, 256 MB cache for both), the pinned images: `ghcr.io/protomaps/go-pmtiles:v1.31.2` (the role's)
and `ghcr.io/maplibre/martin:1.16.1@sha256:59902019…` (multi-arch, amd64 and arm64). Load from `oha` 1.16.0 (the
release binary, checksum checked), 64 connections, keep-alive, `Accept-Encoding: gzip, deflate, br`, latency
correction at fixed rates; 20 s per run, three runs per server and rate, alternating (A B, B A, A B) after a
warm-up of each.

**The request log.** 1,000 synthesised map sessions over the region: a starting zoom from a mountain map's mix
(most time at 11-15), two to eight views each with pans and zoom steps, a 1920x1080 screen of 512 px tiles plus
MapLibre's prefetch ring, base map and elevation always, contours from zoom 11, one of slope, slope classes or
aspect in half the sessions, overzoomed past a dataset's maxzoom; each session asks for a tile once. 261,822
requests over 44,835 distinct tiles (z6-z16; 35 % elevation, 27 % contours, 25 % base, 13 % overlays; 28 % of the
distinct tiles are 204s at the region's edges).

**Correctness first.** Every distinct tile was fetched from both stacks: status, `Content-Type`,
`Content-Encoding`, the decoded body, `Cache-Control`, CORS and the presence of `Content-Length` agreed on all
44,835 (0 differences). Martin by itself adds `Vary: Origin, ...` (its CORS); the role turns Martin's CORS off,
since nginx answers CORS. Tile ETags differ between the servers.

**The machine.** This is a shared workstation, 12 cores and 32 GB, with other heavy jobs running: load averages
of 20 to 215 during the runs (1-minute, given per row), swap full (16 of 17 GB), 31 % system CPU. Treat absolute
numbers as pessimistic; the comparison is what counts, and noise hit both servers alike (alternating runs). The
only oha errors were requests still in flight when a run's time ran out ("aborted due to deadline").

Latency is oha's request time, which for tiles of at most a few hundred KB on loopback is time to first byte
plus microseconds. Per row, the three runs' values; CPU in cores (the container's cgroup); memory is not
compared, since the cgroup counts the page cache of the archives and both sat at their 640 MB limit.

*The tile servers alone* (no nginx):

| Rate (r/s) | Server | Achieved (r/s) | p50 (ms) | p95 (ms) | p99 (ms) | Server CPU | Load |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 500 | pmtiles | 500/500/500 | 0.78/0.79/0.63 | 3.71/3.73/2.12 | 7.56/7.35/4.19 | 0.50/0.50/0.50 | 40-129 |
| 500 | martin | 500/500/500 | 0.57/0.59/0.55 | **1.74/1.75/1.63** | 2.78/2.85/2.68 | 0.20/0.21/0.20 | 33-97 |
| 1,000 | pmtiles | 1,000/1,000/1,000 | 0.86/1.02/0.78 | 5.27/9.49/3.79 | 12.1/21.1/8.25 | 0.94/0.92/1.01 | 18-28 |
| 1,000 | martin | 1,000/1,000/1,000 | 0.54/0.59/0.64 | **1.48/1.82/3.27** | 2.46/3.52/17.3 | 0.36/0.38/0.38 | 19-28 |
| as fast as it goes | pmtiles | 1,541/3,115/3,840 | 24.7/11.6/9.8 | 132/69/53 | 207/114/84 | 1.13/2.20/2.79 | 20-53 |
| as fast as it goes | martin | **6,805/6,727/6,438** | 7.1/7.1/7.3 | 24.9/25.7/27.3 | 40.1/41.6/45.6 | 2.53/2.43/2.34 | 37-46 |

*Behind the container nginx with keep-alive to the tile server* (the role as it is now):

| Rate (r/s) | Server | Achieved (r/s) | p50 (ms) | p95 (ms) | p99 (ms) | Server CPU | nginx CPU | Load |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1,000 | pmtiles | 1,000/1,000/1,000 | 1.57/2.12/1.68 | 7.43/12.7/12.1 | 14.0/26.4/26.0 | 0.92/0.92/0.90 | 0.46/0.47/0.45 | 25-50 |
| 1,000 | martin | 1,000/1,000/1,000 | 1.08/1.10/1.02 | **3.60/3.20/3.14** | 6.69/6.11/21.4 | 0.38/0.40/0.39 | 0.40/0.41/0.40 | 24-41 |
| as fast as it goes | pmtiles | 1,957/1,974/1,838 | 20.7/21.9/23.4 | 101/97/103 | 159/145/158 | 1.42/1.37/1.29 | 0.81/0.79/0.74 | 20-58 |
| as fast as it goes | martin | **4,112/3,975/3,253** | 13.2/13.5/16.8 | 35.4/37.2/45.0 | 50.9/53.9/63.5 | 1.77/1.71/1.40 | 1.58/1.56/1.30 | 32-60 |

*Behind the container nginx as it was* (a variable `proxy_pass`: one new connection to the tile server per tile):

| Rate (r/s) | Server | Achieved (r/s) | p50 (ms) | p95 (ms) | p99 (ms) | Server CPU | nginx CPU | Load |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 100 | pmtiles | 100/100/100 | 2.19/1.74/1.92 | 19.1/37.6/1,859 | 41/150/2,539 | 0.16/0.15/0.16 | 0.08 | 27-58 |
| 100 | martin | 100/100/100 | 1.99/1.90/1.92 | 6.3/6.9/21.7 | 24.9/24.1/38.4 | 0.09 | 0.08 | 33-47 |
| 250 | pmtiles | 250/250/250 | 1,689/1.74/1.85 | 5,368/14.1/1,649 | 6,138/513/3,027 | 0.29-0.34 | 0.16-0.19 | 29-33 |
| 250 | martin | 250/250/250 | 1.61/1.29/1.79 | 23.5/579/8.2 | 391/986/33.9 | 0.18-0.19 | 0.17-0.18 | 34-41 |
| 500 | pmtiles | 500/500/500 | 2.11/1.38/8.35 | 36.5/26.0/81.0 | 105/46.8/130 | 0.65-0.68 | 0.31-1.59 | 37-42 |
| 500 | martin | 500/500/500 | 1.45/20.7/1.85 | 29.2/244/22.8 | 68.6/393/41.3 | 0.34-0.37 | 0.32-1.51 | 34-40 |
| 1,000 | pmtiles | 821/846/462 | 1,511/33/5,191 | 3,386/2,187/10,028 | 3,619/3,009/10,681 | 0.62-0.91 | 1.22-2.33 | 37-75 |
| 1,000 | martin | 580/704/822 | 1,445/2,413/5.4 | 7,996/5,164/2,332 | 8,330/5,603/3,374 | 0.43-0.56 | 1.13-2.20 | 44-83 |
| 2,000 | pmtiles | 978/1,003/435 | 2,846/1,207/5,300 | 9,066/8,220/14,032 | | 0.55-1.05 | 1.93-2.39 | 78-87 |
| 2,000 | martin | 591/890/841 | 6,351/2,383/820 | 13,538/9,496/9,148 | | 0.45-0.54 | 1.23-3.19 | 82-84 |

**What it shows.** Without keep-alive the container nginx's hop, not the tile server, was the stack's ceiling
(about 800 r/s, multi-second p95 from 1,000 r/s, nginx using more CPU than the server) and the two servers could
not be told apart under this machine's load. With keep-alive the hop costs about 1-2 ms at 1,000 r/s and 0.4 of a
core, and the servers' own difference shows through. `sendfile` does not apply: nginx proxies tiles, it does not
read them from disk.

**What the switch buys in production.** Behind Cloudflare with a hit ratio of 95 % or more, the origin sees a
few dozen requests a second, where both servers answer in a few milliseconds; the gain is CPU headroom on a host
the API and the database share, and capacity for cold caches (after a release, before the prewarm, or a crawler)
and bursts. The cost: Martin reads its list of archives at start, so a deploy that adds an archive restarts it
(the role does this; tiles not cached at the edge wait or fail for the moment it takes to start, not measured
here). Martin's directory scan does not descend into `<dataset>/`, hence the explicit list.

**Running it.** It needs the release, the shared roles' checkout, `oha` and the Martin image; it starts its own
containers on Docker networks named `tilebench-*` and removes them after:

```sh
make bench-tiles RELEASE=~/terrain-platform/releases/dev-2026.10.21-2 ROLE=~/roles/roles/mountain_tile_backend \
  OHA=/path/to/oha ARGS="--keepalive --rates 500,1000,max"
```

`--direct` loads the servers alone, `--compare-only` runs only the correctness pass, `--skip-compare` skips it.
Results go to `.tilebench/result.json` (every run with the machine's load at its start).
