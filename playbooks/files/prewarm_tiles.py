#!/usr/bin/env python3
"""Warm the CDN after a release: request zooms 6-12 of every region for every free dataset through the public
tile hostname, so the first visitor after a release never waits for the origin.

The tiles come from the release itself: capabilities.json (its regions' bounding boxes and datasets), each
dataset's TileJSON (its tile URL template, zoom range and bounds). A region gets the tiles covering its bbox
clipped to the dataset's bounds, at the zooms both 6-12 and the dataset's range allow (a dataset from zoom 11
gets 11 and 12). Premium datasets are skipped: they are not cached publicly.

Run it from a machine in the EU once `current` has moved (docs/tiles-cdn.md):

    playbooks/files/prewarm_tiles.py --base-url https://tiles.example.org
    playbooks/files/prewarm_tiles.py --base-url https://tiles.example.org --dry-run

Standard library only. Exit status 0 when every tile answered 200, 204 or 404 (an archive may lack tiles at the
edges), 1 when a request failed or answered otherwise, 2 when capabilities or a TileJSON could not be read.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

USER_AGENT = "terra-prewarm/1"
# What a browser sends, so the CDN caches the variant browsers get.
ACCEPT_ENCODING = "gzip, deflate, br"
# Answers that mean the tile is cached or there is no tile there: both are fine after a release.
FINE = {200, 204, 404}
MAX_LATITUDE = 85.0511287798066


def tiles_covering(bbox, z):
    """(x, y) of every Web Mercator tile at zoom z touching bbox [west, south, east, north] in degrees."""
    west, south, east, north = bbox
    n = 2**z

    def x_of(lon):
        return min(n - 1, max(0, int((lon + 180.0) / 360.0 * n)))

    def y_of(lat):
        lat = max(-MAX_LATITUDE, min(MAX_LATITUDE, lat))
        r = math.radians(lat)
        return min(n - 1, max(0, int((1.0 - math.asinh(math.tan(r)) / math.pi) / 2.0 * n)))

    for x in range(x_of(west), x_of(east) + 1):
        for y in range(y_of(north), y_of(south) + 1):
            yield x, y


def intersect(a, b):
    """The overlap of two [west, south, east, north] boxes, or None."""
    box = [max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])]
    return box if box[0] < box[2] and box[1] < box[3] else None


def get_json(url, timeout, headers):
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 - the operator's own base URL
        return json.load(response)


def plan(base_url, capabilities_path, min_zoom, max_zoom, timeout, headers):
    """Every tile URL to request as {url: dataset}, with the work per dataset and zoom and what was skipped."""
    capabilities_url = urljoin(base_url, capabilities_path)
    capabilities = get_json(capabilities_url, timeout, headers)
    datasets = {d["id"]: d for d in capabilities.get("datasets", [])}
    urls, counts, skipped = {}, Counter(), []
    tilejsons = {}
    for region in capabilities.get("regions", []):
        for did in region.get("datasets", []):
            dataset = datasets.get(did)
            if dataset is None:
                skipped.append(f"{region['id']}/{did}: not in capabilities' datasets")
                continue
            if dataset.get("tier", "free") != "free":
                skipped.append(f"{did}: tier {dataset['tier']}, not cached publicly")
                continue
            if did not in tilejsons:
                tilejsons[did] = get_json(urljoin(capabilities_url, dataset["tilejson"]), timeout, headers)
            tilejson = tilejsons[did]
            template = urljoin(base_url, tilejson["tiles"][0])
            box = intersect(region["bbox"], tilejson.get("bounds", [-180, -MAX_LATITUDE, 180, MAX_LATITUDE]))
            low = max(min_zoom, tilejson.get("minzoom", 0))
            high = min(max_zoom, tilejson.get("maxzoom", 22))
            if box is None or low > high:
                skipped.append(f"{region['id']}/{did}: no tiles at zooms {min_zoom}-{max_zoom} in the region")
                continue
            for z in range(low, high + 1):
                for x, y in tiles_covering(box, z):
                    url = template.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
                    if url not in urls:
                        urls[url] = did
                        counts[(did, z)] += 1
    return capabilities.get("release"), urls, counts, sorted(set(skipped))


def fetch(url, timeout, headers):
    """(status or None, CF-Cache-Status, bytes, seconds, error) of one GET, body read in full."""
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": ACCEPT_ENCODING, **headers})
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310 - the operator's own base URL
            body = response.read()
            return response.status, response.headers.get("CF-Cache-Status", "-"), len(body), time.monotonic() - started, None
    except HTTPError as e:
        e.read()
        return e.code, e.headers.get("CF-Cache-Status", "-"), 0, time.monotonic() - started, None
    except (URLError, OSError, TimeoutError) as e:
        return None, "-", 0, time.monotonic() - started, str(getattr(e, "reason", e))


def warm(urls, concurrency, timeout, headers):
    statuses, cache, failures = Counter(), Counter(), []
    total_bytes, latencies = 0, []
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for url, (status, cf, size, seconds, error) in zip(urls, pool.map(lambda u: fetch(u, timeout, headers), urls)):
            statuses[status if status is not None else "error"] += 1
            cache[cf] += 1
            total_bytes += size
            latencies.append(seconds)
            if status not in FINE:
                failures.append(f"{url}: {error or status}")
    latencies.sort()
    return {
        "requests": len(urls),
        "seconds": round(time.monotonic() - started, 2),
        "bytes": total_bytes,
        "status": {str(k): v for k, v in sorted(statuses.items(), key=lambda kv: str(kv[0]))},
        "cf_cache_status": dict(sorted(cache.items())),
        "p50_ms": round(latencies[len(latencies) // 2] * 1000, 1) if latencies else None,
        "p95_ms": round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] * 1000, 1) if latencies else None,
        "failures": failures,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", required=True, help="the public tile hostname, e.g. https://tiles.example.org")
    parser.add_argument("--capabilities", default="/api/capabilities",
                        help="capabilities' path on that host (default /api/capabilities)")
    parser.add_argument("--min-zoom", type=int, default=6)
    parser.add_argument("--max-zoom", type=int, default=12)
    parser.add_argument("--concurrency", type=int, default=16, help="parallel requests (default 16)")
    parser.add_argument("--timeout", type=float, default=30.0, help="seconds per request (default 30)")
    parser.add_argument("--header", action="append", default=[], metavar="NAME:VALUE",
                        help="an extra request header, e.g. for a staging host behind access control")
    parser.add_argument("--dry-run", action="store_true",
                        help="read capabilities and TileJSON, count the tiles, request none")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = parser.parse_args(argv)
    if not 0 <= args.min_zoom <= args.max_zoom <= 24:
        parser.error("needs 0 <= --min-zoom <= --max-zoom <= 24")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    headers = dict(h.split(":", 1) for h in args.header)
    headers = {k.strip(): v.strip() for k, v in headers.items()}
    base_url = args.base_url.rstrip("/") + "/"

    try:
        release, urls, counts, skipped = plan(base_url, args.capabilities, args.min_zoom, args.max_zoom,
                                              args.timeout, headers)
    except (HTTPError, URLError, OSError, ValueError, KeyError) as e:
        print(f"prewarm: cannot read the release's capabilities or TileJSON: {e}", file=sys.stderr)
        return 2

    summary = {
        "base_url": base_url,
        "release": release,
        "zooms": [args.min_zoom, args.max_zoom],
        "tiles": len(urls),
        "per_dataset_zoom": {f"{d}/z{z}": n for (d, z), n in sorted(counts.items())},
        "skipped": skipped,
        "dry_run": args.dry_run,
    }
    if not args.dry_run:
        summary.update(warm(list(urls), args.concurrency, args.timeout, headers))

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(f"release {release} at {base_url}: {len(urls)} tiles at zooms {args.min_zoom}-{args.max_zoom}")
        for key, n in summary["per_dataset_zoom"].items():
            print(f"  {key}: {n}")
        for line in skipped:
            print(f"  skipped {line}")
        if args.dry_run:
            print("dry run: nothing requested")
        else:
            print(f"requested {summary['requests']} in {summary['seconds']} s, {summary['bytes']} bytes, "
                  f"p50 {summary['p50_ms']} ms, p95 {summary['p95_ms']} ms")
            print(f"  status: {summary['status']}")
            print(f"  CF-Cache-Status: {summary['cf_cache_status']}")
            for failure in summary["failures"][:20]:
                print(f"  failed {failure}")
            if len(summary["failures"]) > 20:
                print(f"  ... and {len(summary['failures']) - 20} more")
    return 1 if summary.get("failures") else 0


if __name__ == "__main__":
    sys.exit(main())
