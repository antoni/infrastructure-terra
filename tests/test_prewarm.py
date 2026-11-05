from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "playbooks/files/prewarm_tiles.py"
TATRAS = [19.75, 49.15, 20.05, 49.25]

CAPABILITIES = {
    "release": "2026.11.0",
    "datasets": [
        {"id": "elevation", "tier": "free", "tilejson": "/releases/2026.11.0/tilejson/elevation.json"},
        {"id": "slope", "tier": "free", "tilejson": "/releases/2026.11.0/tilejson/slope.json"},
        {"id": "ski", "tier": "premium", "tilejson": "/releases/2026.11.0/tilejson/ski.json"},
    ],
    "regions": [
        {"id": "tatras", "bbox": TATRAS, "datasets": ["elevation", "slope", "ski"]},
        # Overlaps the Tatras: tiles both regions need are requested once.
        {"id": "tatras-west", "bbox": [19.70, 49.15, 19.80, 49.25], "datasets": ["elevation"]},
    ],
}
TILEJSON = {
    "elevation": {"tiles": ["/tiles/elevation/aaaaaaaaaaaa/{z}/{x}/{y}.webp"], "minzoom": 0, "maxzoom": 16,
                  "bounds": [19.0, 48.0, 21.0, 50.0]},
    "slope": {"tiles": ["/tiles/slope/bbbbbbbbbbbb/{z}/{x}/{y}.mvt"], "minzoom": 11, "maxzoom": 15,
              "bounds": [19.9, 49.15, 20.05, 49.25]},
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("Accept-Encoding")))
        if self.path == "/api/capabilities":
            return self.send(200, json.dumps(CAPABILITIES).encode())
        if m := re.fullmatch(r"/releases/2026\.11\.0/tilejson/([a-z-]+)\.json", self.path):
            if m[1] in TILEJSON:
                return self.send(200, json.dumps(TILEJSON[m[1]]).encode())
        if self.path.startswith("/tiles/"):
            if self.path in self.server.broken:
                return self.send(502, b"")
            return self.send(200, b"tile", {"CF-Cache-Status": "MISS"})
        self.send(404, b"")

    def send(self, status, body, headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Prewarm(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests, self.server.broken = [], set()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def run_script(self, *extra):
        done = subprocess.run([sys.executable, str(SCRIPT), "--base-url", self.base, "--json", *extra],
                              capture_output=True, text=True, check=False, timeout=60)
        return done.returncode, json.loads(done.stdout) if done.stdout.strip() else None, done.stderr

    def tile_requests(self):
        return [p for p, _ in self.server.requests if p.startswith("/tiles/")]

    def test_warms_zooms_6_to_12_of_every_region_for_every_free_dataset(self):
        code, summary, _ = self.run_script("--concurrency", "4")
        self.assertEqual(code, 0)
        tiles = self.tile_requests()
        self.assertEqual(len(tiles), len(set(tiles)), "a tile was requested twice")
        self.assertEqual(summary["requests"], len(tiles))
        self.assertEqual(summary["status"], {"200": len(tiles)})
        self.assertEqual(summary["cf_cache_status"], {"MISS": len(tiles)})
        zooms = {int(p.split("/")[4]) for p in tiles if p.startswith("/tiles/elevation/")}
        self.assertEqual(zooms, set(range(6, 13)))
        # slope starts at zoom 11 and covers only part of the region.
        slope = [p for p in tiles if p.startswith("/tiles/slope/")]
        self.assertEqual({int(p.split("/")[4]) for p in slope}, {11, 12})
        self.assertIn("/tiles/slope/bbbbbbbbbbbb/12/2274/1403.mvt", slope)  # 19.9-20.05 E, 49.15-49.25 N at z12
        self.assertNotIn("/tiles/slope/bbbbbbbbbbbb/12/2272/1403.mvt", slope)  # west of slope's bounds
        self.assertFalse(any("/ski/" in p for p in tiles))
        self.assertIn("ski: tier premium, not cached publicly", summary["skipped"])
        self.assertTrue(all(enc and "gzip" in enc for p, enc in self.server.requests if p.startswith("/tiles/")))

    def test_the_summary_counts_tiles_per_dataset_and_zoom(self):
        _, summary, _ = self.run_script("--dry-run")
        self.assertEqual(summary["per_dataset_zoom"]["elevation/z6"], 1)
        self.assertEqual(sum(summary["per_dataset_zoom"].values()), summary["tiles"])
        self.assertEqual(set(k.split("/")[0] for k in summary["per_dataset_zoom"]), {"elevation", "slope"})

    def test_a_dry_run_requests_no_tiles(self):
        code, summary, _ = self.run_script("--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(summary["dry_run"])
        self.assertGreater(summary["tiles"], 0)
        self.assertEqual(self.tile_requests(), [])

    def test_the_zoom_range_is_configurable(self):
        _, summary, _ = self.run_script("--dry-run", "--min-zoom", "8", "--max-zoom", "9")
        self.assertEqual(set(summary["per_dataset_zoom"]), {"elevation/z8", "elevation/z9"})
        self.assertIn("tatras/slope: no tiles at zooms 8-9 in the region", summary["skipped"])

    def test_a_failed_tile_fails_the_run_and_is_named(self):
        self.server.broken.add("/tiles/elevation/aaaaaaaaaaaa/6/35/21.webp")
        code, summary, _ = self.run_script()
        self.assertEqual(code, 1)
        self.assertEqual(summary["status"]["502"], 1)
        self.assertEqual(summary["failures"], [f"{self.base}/tiles/elevation/aaaaaaaaaaaa/6/35/21.webp: 502"])

    def test_unreadable_capabilities_stop_before_any_tile(self):
        code, summary, stderr = self.run_script("--capabilities", "/nowhere.json")
        self.assertEqual(code, 2)
        self.assertIsNone(summary)
        self.assertIn("cannot read the release's capabilities", stderr)
        self.assertEqual(self.tile_requests(), [])

    def test_the_human_summary(self):
        done = subprocess.run([sys.executable, str(SCRIPT), "--base-url", self.base], capture_output=True,
                              text=True, check=False, timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertRegex(done.stdout, r"release 2026\.11\.0 at .*: \d+ tiles at zooms 6-12")
        self.assertIn("CF-Cache-Status: {'MISS':", done.stdout)


if __name__ == "__main__":
    unittest.main()
