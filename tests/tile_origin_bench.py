#!/usr/bin/env python3
"""The tile origin benchmark: `pmtiles serve` against Martin over the same PMTiles archives, each behind the
mountain_tile_backend role's own container nginx config, loaded with oha at increasing rates over a synthesised
tile-request log (docs/tiles-cdn.md, "The origin benchmark").

    tests/tile_origin_bench.py --release ~/terrain-platform/releases/dev-2026.10.21-2 \
        --role ~/roles/roles/mountain_tile_backend --oha /path/to/oha --martin-image ghcr.io/maplibre/martin:1.16.1@sha256:...

The release is mounted read-only and never changed. Two stacks run side by side, each on a Docker network of its
own: nginx (the role's default.conf) in front of the tile server, which answers to the name `pmtiles` on that
network. Martin names a source by id and answers /{id}/{z}/{x}/{y}, so its stack's config differs in one line,
the rewrite of the internal /__pmtiles/ location. Before any load, every URL of the log is fetched from both
stacks and the status, Content-Type, Content-Encoding and body must agree. Runs alternate between the stacks
(A B, then B A) at each rate, after a warm-up pass of each. Results go to --out as JSON and a Markdown table.
"""
import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from jinja2 import Environment, FileSystemLoader, StrictUndefined

ACCEPT_ENCODING = "gzip, deflate, br"
PREFIX = "tilebench"


def sh(*args, check=True, capture=True):
    done = subprocess.run(args, capture_output=capture, text=True, check=False)
    if check and done.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed:\n{done.stdout}{done.stderr}")
    return done.stdout.strip() if capture else ""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def role_defaults(role):
    import yaml

    return yaml.safe_load((role / "defaults/main.yml").read_text())


def render_conf(role):
    env = Environment(loader=FileSystemLoader(role / "templates"), undefined=StrictUndefined, keep_trailing_newline=True)
    defaults = role_defaults(role)
    return env.get_template("default.conf.j2").render(
        mountain_tile_backend_current_cache_seconds=defaults["mountain_tile_backend_current_cache_seconds"],
        mountain_tile_backend_immutable_cache_seconds=defaults["mountain_tile_backend_immutable_cache_seconds"],
    )


def martin_conf(conf):
    """The role's config with the internal location rewritten to Martin's /{dataset}-{hash}/{z}/{x}/{y}."""
    old = "rewrite ^/__pmtiles/(.*)$ /$1 break;"
    if old not in conf:
        raise RuntimeError("the role's default.conf no longer has the rewrite this benchmark replaces")
    new = 'rewrite "^/__pmtiles/([^/]+)/([^/]+)/([0-9]+)/([0-9]+)/([0-9]+)\\.[a-z0-9]+$" /$1-$2/$3/$4/$5 break;'
    return conf.replace(old, new)


def keepalive_conf(conf):
    """The config with nginx keeping connections to the tile server open: an upstream block that re-resolves the
    name (open-source nginx 1.27.3 or newer) in place of the variable proxy_pass, which opens one per request."""
    for old in ('proxy_pass http://$pmtiles_upstream;', '    set $pmtiles_upstream "pmtiles:8080";\n'):
        if old not in conf:
            raise RuntimeError(f"the role's default.conf no longer has {old.strip()!r}")
    upstream = ("upstream tile_server {\n    zone tile_server 64k;\n    resolver 127.0.0.11 ipv6=off valid=10s;\n"
                "    server pmtiles:8080 resolve;\n    keepalive 32;\n}\n\n")
    conf = conf.replace('    set $pmtiles_upstream "pmtiles:8080";\n', "")
    return upstream + conf.replace("proxy_pass http://$pmtiles_upstream;", "proxy_pass http://tile_server;")


# --- The request log -------------------------------------------------------------------------------------------

def tile_xy(lon, lat, z):
    n = 2**z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def request_log(release, sessions, seed):
    """URL paths of a synthesised day of map sessions over the release's region.

    A session opens the map at a zoom drawn from a mountain map's mix (most time at 11-15), then pans and
    zooms a few times. Each view asks for the tiles a 1920x1080 screen of 512 px tiles covers (4x3, plus a
    ring MapLibre prefetches: 6x5) of the base map and elevation, of contours from zoom 11, and of one
    overlay (slope, slope classes or aspect) in half the sessions; a dataset past its maxzoom is overzoomed
    (its maxzoom tiles). A session asks for a tile once (the browser caches it); sessions don't share.
    """
    rng = random.Random(seed)
    tilejson = {p.stem: json.loads(p.read_text()) for p in (release / "tilejson").glob("*.json")}
    west, south, east, north = tilejson["base"]["bounds"]
    zoom_weights = {6: 1, 7: 1, 8: 2, 9: 3, 10: 5, 11: 9, 12: 12, 13: 15, 14: 17, 15: 16, 16: 10}
    overlays = [d for d in ("slope", "slope-classes", "aspect") if d in tilejson]
    log = []
    for _ in range(sessions):
        z = rng.choices(list(zoom_weights), weights=list(zoom_weights.values()))[0]
        lon, lat = rng.uniform(west, east), rng.uniform(south, north)
        active = ["base", "elevation"] + (["contours"] if "contours" in tilejson else [])
        if overlays and rng.random() < 0.5:
            active.append(rng.choice(overlays))
        seen = set()
        for _ in range(rng.randint(2, 8)):
            for did in active:
                doc = tilejson[did]
                if z < doc["minzoom"]:
                    continue
                tz = min(z, doc["maxzoom"])
                cx, cy = tile_xy(lon, lat, tz)
                span = 1 if tz < z else 3  # overzoomed: fewer distinct tiles
                for dx in range(-span, span + 1):
                    for dy in range(-2 if span == 3 else -1, (2 if span == 3 else 1) + 1):
                        path = doc["tiles"][0].format(z=tz, x=cx + dx, y=cy + dy)
                        if path not in seen:
                            seen.add(path)
                            log.append(path)
            # Pan up to half a screen, sometimes zoom by one.
            step = 360.0 / 2**z
            lon = min(max(lon + rng.uniform(-2, 2) * step, west), east)
            lat = min(max(lat + rng.uniform(-1.5, 1.5) * step * 0.65, south), north)
            if rng.random() < 0.35:
                z = min(16, max(6, z + rng.choice((-1, 1))))
    rng.shuffle(log)
    return log


# --- The stacks ------------------------------------------------------------------------------------------------

class Stack:
    def __init__(self, name, work, release, conf, server_args, server_image, server_mounts, args):
        self.name, self.port, self.server_port = name, free_port(), free_port()
        self.net = f"{PREFIX}-{name}"
        self.nginx, self.server = f"{PREFIX}-{name}-nginx", f"{PREFIX}-{name}-server"
        conf_path = work / f"{name}.conf"
        conf_path.write_text(conf)
        sh("docker", "network", "create", self.net)
        sh("docker", "run", "-d", "--name", self.server, "--network", self.net, "--network-alias", "pmtiles",
           "-p", f"127.0.0.1:{self.server_port}:8080",
           "--read-only", "--tmpfs", "/tmp", "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL",
           "--user", "65534:65534", "--memory", args.server_memory, "--pids-limit", "128",
           *sum((["-v", m] for m in server_mounts), []), server_image, *server_args)
        sh("docker", "run", "-d", "--name", self.nginx, "--network", self.net, "--init",
           "-p", f"127.0.0.1:{self.port}:80", "--read-only", "--tmpfs", "/var/cache/nginx", "--tmpfs", "/run",
           "--tmpfs", "/tmp", "--security-opt", "no-new-privileges:true", "--cap-drop", "ALL",
           "--cap-add", "CHOWN", "--cap-add", "NET_BIND_SERVICE", "--cap-add", "SETGID", "--cap-add", "SETUID",
           "--memory", args.nginx_memory, "--pids-limit", "128",
           "-v", f"{conf_path}:/etc/nginx/conf.d/default.conf:ro", "-v", f"{release}:/srv/releases/current:ro",
           args.nginx_image)
        self.base = f"http://127.0.0.1:{self.port}"
        self.server_base = f"http://127.0.0.1:{self.server_port}"
        for _ in range(60):
            try:
                with urlopen(self.base + "/healthz", timeout=2) as r:
                    if r.status == 204:
                        break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError(f"{name}: nginx never became healthy:\n{sh('docker', 'logs', self.server, check=False)}")

    def cgroup(self, container):
        cid = sh("docker", "inspect", "--format", "{{.Id}}", container)
        return Path(f"/sys/fs/cgroup/system.slice/docker-{cid}.scope")

    def usage(self):
        """CPU seconds used so far and memory now, per container (cgroup v2)."""
        out = {}
        for role, container in (("server", self.server), ("nginx", self.nginx)):
            group = self.cgroup(container)
            stat = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
            peak = group / "memory.peak"
            out[role] = {
                "cpu_s": int(stat["usage_usec"]) / 1e6,
                "mem_mb": int((group / "memory.current").read_text()) / 2**20,
                "mem_peak_mb": int(peak.read_text()) / 2**20 if peak.exists() else None,
            }
        return out

    def remove(self):
        sh("docker", "rm", "-f", self.nginx, self.server, check=False)
        sh("docker", "network", "rm", self.net, check=False)


def get(base, path):
    request = Request(base + path, headers={"Accept-Encoding": ACCEPT_ENCODING})
    try:
        with urlopen(request, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except HTTPError as e:
        return e.code, dict(e.headers), e.read()


def compare(stacks, paths):
    """Every URL from both stacks: status, Content-Type, Content-Encoding, the decoded body, the caching and CORS
    headers and whether Content-Length is sent (Cache Reserve keeps only responses that have it) must agree.
    Returns the differences and the status mix."""
    import gzip

    from concurrent.futures import ThreadPoolExecutor

    def answer(stack, path):
        status, headers, body = get(stack.base, path)
        headers = {k.lower(): v for k, v in headers.items()}
        if headers.get("content-encoding") == "gzip":
            body = gzip.decompress(body)
        return (status, headers.get("content-type"), headers.get("content-encoding"),
                hashlib.sha256(body).hexdigest(), headers.get("cache-control"),
                headers.get("access-control-allow-origin"), "content-length" in headers)

    def both(path):
        return path, [answer(stack, path) for stack in stacks]

    differences, statuses = [], Counter()
    with ThreadPoolExecutor(max_workers=16) as pool:
        for path, answers in pool.map(both, paths):
            statuses[answers[0][0]] += 1
            if answers[0] != answers[1]:
                differences.append({"path": path, **{s.name: a for s, a in zip(stacks, answers)}})
    return differences, statuses


def machine():
    load = os.getloadavg()
    mem = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    return {"load_1_5_15": [round(x, 2) for x in load], "cpus": os.cpu_count(),
            "mem_available_gb": round(mem["MemAvailable"] / 2**20, 1),
            "swap_used_gb": round((mem["SwapTotal"] - mem["SwapFree"]) / 2**20, 1)}


def direct_path(server, path):
    """/tiles/<dataset>/<hash>/z/x/y.ext as pmtiles serve (/<dataset>/<hash>/z/x/y.ext) or Martin (/<dataset>-<hash>/z/x/y)
    is asked for it behind nginx."""
    _, _, dataset, version, z, x, y = path.split("/")
    if server == "martin":
        return f"/{dataset}-{version}/{z}/{x}/{y.split('.')[0]}"
    return f"/{dataset}/{version}/{z}/{x}/{y.replace('.pbf', '.mvt')}"


def oha(args, stack, urls_file, rate, seconds):
    command = [args.oha, "--no-tui", "--output-format", "json", "-z", f"{seconds}s", "-c", str(args.connections),
               "-H", f"Accept-Encoding: {ACCEPT_ENCODING}", "--urls-from-file", str(urls_file)]
    if rate:
        command += ["-q", str(rate), "--latency-correction"]
    before, load = stack.usage(), machine()
    started = time.monotonic()
    raw = json.loads(sh(*command))
    elapsed = time.monotonic() - started
    after = stack.usage()
    summary = raw["summary"]
    pct = raw.get("latencyPercentiles", {})
    return {
        "server": stack.name, "rate": rate or "max", "seconds": round(elapsed, 1), "machine": load,
        "requests_per_s": round(summary["requestsPerSec"], 1),
        "success_rate": summary["successRate"],
        "p50_ms": round(pct["p50"] * 1000, 2), "p95_ms": round(pct["p95"] * 1000, 2),
        "p99_ms": round(pct["p99"] * 1000, 2), "max_ms": round(summary["slowest"] * 1000, 2),
        "status": raw.get("statusCodeDistribution", {}), "errors": raw.get("errorDistribution", {}),
        "cpu_cores": {k: round((after[k]["cpu_s"] - before[k]["cpu_s"]) / elapsed, 2) for k in after},
        "mem_mb": {k: round(after[k]["mem_mb"], 1) for k in after},
        "mem_peak_mb": {k: after[k]["mem_peak_mb"] and round(after[k]["mem_peak_mb"], 1) for k in after},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--role", type=Path, required=True, help="the mountain_tile_backend role's directory")
    parser.add_argument("--oha", required=True)
    parser.add_argument("--martin-image", required=True)
    parser.add_argument("--out", type=Path, default=Path(".tilebench"))
    parser.add_argument("--rates", default="100,250,500,1000,2000")
    parser.add_argument("--seconds", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--connections", type=int, default=64)
    parser.add_argument("--sessions", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=20261105)
    parser.add_argument("--cache-mb", type=int, default=None, help="both servers' tile cache (the role's by default)")
    parser.add_argument("--server-memory", default=None, help="both servers' memory limit (the role's by default)")
    parser.add_argument("--nginx-memory", default=None)
    parser.add_argument("--compare-only", action="store_true")
    parser.add_argument("--keepalive", action="store_true", help="nginx keeps connections to the tile server open")
    parser.add_argument("--direct", action="store_true", help="load the tile servers directly, not through nginx")
    parser.add_argument("--skip-compare", action="store_true", help="skip the correctness pass (run it once first)")
    args = parser.parse_args()

    release, role = args.release.resolve(), args.role.resolve()
    defaults = role_defaults(role)
    cache_mb = args.cache_mb or defaults["mountain_tile_backend_pmtiles_cache_size_mb"]
    args.server_memory = args.server_memory or f"{cache_mb + 384}m"
    args.nginx_memory = args.nginx_memory or defaults["mountain_tile_backend_nginx_memory_limit"]
    args.nginx_image = defaults["mountain_tile_backend_nginx_image"]
    pmtiles_image = defaults["mountain_tile_backend_pmtiles_image"]
    work = args.out.resolve()
    work.mkdir(parents=True, exist_ok=True)

    log = request_log(release, args.sessions, args.seed)
    urls_by = {}
    unique = sorted(set(log))
    (work / "paths.txt").write_text("\n".join(log) + "\n")

    archives = sorted((release / "pmtiles").glob("*/*.pmtiles"))
    martin_yaml = {"listen_addresses": "0.0.0.0:8080", "cache_size_mb": cache_mb, "cors": False,
                   "pmtiles": {"sources": {f"{a.parent.name}-{a.stem}": f"/data/{a.parent.name}/{a.name}" for a in archives}}}
    import yaml
    (work / "martin.yaml").write_text(yaml.safe_dump(martin_yaml, sort_keys=False))

    conf = render_conf(role)
    if args.keepalive:
        conf = keepalive_conf(conf)
    for name in ("pmtiles", "martin"):
        sh("docker", "rm", "-f", f"{PREFIX}-{name}-nginx", f"{PREFIX}-{name}-server", check=False)
        sh("docker", "network", "rm", f"{PREFIX}-{name}", check=False)
    stacks = []
    try:
        stacks.append(Stack("pmtiles", work, release, conf,
                            ["serve", "/data", "--port=8080", f"--cache-size={cache_mb}"], pmtiles_image,
                            [f"{release / 'pmtiles'}:/data:ro"], args))
        stacks.append(Stack("martin", work, release, martin_conf(conf),
                            ["--config", "/config/martin.yaml"], args.martin_image,
                            [f"{release / 'pmtiles'}:/data:ro", f"{work / 'martin.yaml'}:/config/martin.yaml:ro"], args))
        for stack in stacks:
            urls_by[stack.name] = work / f"urls-{stack.name}.txt"
            if args.direct:  # the tile server alone, at the path the container nginx would ask it for
                urls_by[stack.name].write_text("".join(f"{stack.server_base}{direct_path(stack.name, p)}\n" for p in log))
            else:
                urls_by[stack.name].write_text("".join(f"{stack.base}{p}\n" for p in log))

        print(f"log: {len(log)} requests, {len(unique)} distinct tiles"
              + ("" if args.skip_compare else "; comparing both stacks on every one"), flush=True)
        differences, statuses = compare(stacks, [] if args.skip_compare else unique)
        result = {"release": release.name, "direct": args.direct, "keepalive": args.keepalive, "compared": not args.skip_compare, "log_requests": len(log), "distinct_tiles": len(unique),
                  "datasets": dict(Counter(p.split("/")[2] for p in log)),
                  "zooms": dict(sorted(Counter(int(p.split("/")[4]) for p in log).items())),
                  "status_of_distinct": dict(statuses), "differences": differences[:50],
                  "difference_count": len(differences), "images": {"pmtiles": pmtiles_image,
                  "martin": args.martin_image, "nginx": args.nginx_image}, "cache_mb": cache_mb,
                  "machine_before": machine(), "runs": []}
        (work / "result.json").write_text(json.dumps(result, indent=2))
        if not args.skip_compare:
            print(f"differences: {len(differences)}; status mix {dict(statuses)}", flush=True)
        if differences or args.compare_only:
            print(json.dumps(differences[:5], indent=2))
            return 1 if differences else 0

        by_name = {s.name: s for s in stacks}
        for stack in stacks:  # warm-up: the page cache and both servers' caches
            oha(args, stack, urls_by[stack.name], None, 15)
        rates = [int(r) if r != "max" else None for r in args.rates.split(",")]
        for rate in rates:
            for repeat in range(args.repeats):
                order = ["pmtiles", "martin"] if repeat % 2 == 0 else ["martin", "pmtiles"]
                for name in order:
                    run = oha(args, by_name[name], urls_by[name], rate, args.seconds)
                    run["repeat"] = repeat
                    result["runs"].append(run)
                    print(json.dumps({k: run[k] for k in ("server", "rate", "requests_per_s", "p50_ms", "p95_ms",
                                                         "p99_ms", "success_rate", "cpu_cores")}), flush=True)
                    (work / "result.json").write_text(json.dumps(result, indent=2))
        result["machine_after"] = machine()
        (work / "result.json").write_text(json.dumps(result, indent=2))
    finally:
        for stack in stacks:
            stack.remove()
    return 0


if __name__ == "__main__":
    sys.exit(main())
