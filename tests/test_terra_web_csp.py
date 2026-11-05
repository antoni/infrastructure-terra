"""terra_web refuses a build whose Content-Security-Policy blocks the origins the app reads from (roles/terra_web/tasks/
csp.yml): the tile origin, and the public reads' name the API announces as publicReadsBase. Runs that task file on its
own with Ansible on this machine."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ANSIBLE_PLAYBOOK = ROOT / ".venv/bin/ansible-playbook"
TILES = "https://tiles.terra.test"
READS = "https://reads.terra.test"


def policy(connect, img=()):
    return "; ".join([
        "default-src 'self'",
        " ".join(["img-src 'self' data: blob:", *img]),
        " ".join(["connect-src 'self'", *connect, "https://identitytoolkit.googleapis.com"]),
        "object-src 'none'",
    ])


@unittest.skipUnless(ANSIBLE_PLAYBOOK.exists(), "needs the controller's virtualenv (make setup)")
class BuildPolicyCheck(unittest.TestCase):
    def check(self, csp, tile_origin="", public_reads_origin=""):
        with tempfile.TemporaryDirectory() as tmp:
            variables = {
                "terra_web_security_headers": {"Content-Security-Policy": csp} if csp is not None else {},
                "terra_web_tile_origin": tile_origin,
                "terra_web_public_reads_origin": public_reads_origin,
            }
            Path(tmp, "vars.json").write_text(json.dumps(variables))
            Path(tmp, "check.yml").write_text(f"""
- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.builtin.import_tasks: {ROOT}/roles/terra_web/tasks/csp.yml
""")
            result = subprocess.run([str(ANSIBLE_PLAYBOOK), "-i", "localhost,", str(Path(tmp, "check.yml")),
                                     "-e", f"@{Path(tmp, 'vars.json')}"], cwd=ROOT, capture_output=True, text=True)
            return result.returncode == 0, result.stdout

    def test_accepts_a_policy_with_both_origins(self):
        ok, out = self.check(policy([TILES, READS], [TILES]), TILES, READS)
        self.assertTrue(ok, out)

    def test_refuses_a_policy_without_the_public_reads_origin(self):
        ok, out = self.check(policy([TILES], [TILES]), TILES, READS)
        self.assertFalse(ok)
        self.assertIn("PUBLIC_READS_ORIGIN=https://reads.terra.test", out)

    def test_the_public_reads_origin_must_be_in_connect_src(self):
        ok, _ = self.check(policy([TILES], [TILES, READS]), TILES, READS)
        self.assertFalse(ok)

    def test_a_longer_name_does_not_count(self):
        ok, _ = self.check(policy([READS + ".evil.test"]), "", READS)
        self.assertFalse(ok)

    def test_nothing_is_checked_when_the_name_is_off(self):
        ok, out = self.check(policy([TILES], [TILES]), TILES, "")
        self.assertTrue(ok, out)

    def test_still_refuses_a_policy_without_the_tiles(self):
        ok, out = self.check(policy([READS]), TILES, READS)
        self.assertFalse(ok)
        self.assertIn("TILE_ORIGIN=", out)

    def test_a_build_without_security_headers_is_left_to_its_warning(self):
        ok, out = self.check(None, TILES, READS)
        self.assertTrue(ok, out)


if __name__ == "__main__":
    unittest.main()
