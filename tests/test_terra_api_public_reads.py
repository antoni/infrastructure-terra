"""The API's public-reads vhost (roles/terra_api, docs/terra-api.md, "The public-reads name"), rendered by Ansible from
the role's own templates and defaults and served by nginx in a container, next to the direct vhost and in front of a
stub API that echoes what reaches it.

Two Docker networks stand in for the internet: requests from the host to the container's address on the first come from
that network's gateway, which the test's real-IP snippet names as Cloudflare; requests to its address on the second
come from an address outside Cloudflare's ranges. Needs Docker and the nginx image (skipped otherwise)."""

import http.client
import json
import shutil
import ssl
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/terra_api"
ANSIBLE_PLAYBOOK = ROOT / ".venv/bin/ansible-playbook"
IMAGE = "nginx:1.28"
API = "api.terra.test"
READS = "reads.terra.test"
PUBLIC_PATHS = ["/api/capabilities", "/api/bulletins", "/api/bulletins/zones", "/api/forecast/point", "/api/search",
                "/api/warnings"]
# Every other path of openapi/openapi.yaml (terra), the user data first, and tricks that normalise to one of them.
REFUSED_PATHS = ["/api/me", "/api/me/export", "/api/me/consents", "/api/me/invite", "/api/routes", "/api/routes/r1",
                 "/api/routes/r1/visibility", "/api/routes/r1/folder", "/api/shared/routes/r1", "/api/folders",
                 "/api/folders/f1", "/api/overlays", "/api/overlays/o1", "/api/billing/account",
                 "/api/billing/checkout", "/api/billing/apple/purchases", "/api/tiles/token", "/api/rum",
                 "/api/route", "/api/terrain/point", "/api/terrain/profile", "/api/legal/current", "/api/content/c1",
                 "/healthz", "/", "/api/", "/api/capabilities/", "/api/search/x", "/api/bulletins/../me",
                 "/api/bulletins/%2e%2e/me", "/api//me", "/API/me"]

STUB_API = """
# The API stand-in: answers everything, echoing what reached it.
server {
    listen 127.0.0.1:8081;
    location / {
        add_header X-Echo-Uri "$request_uri";
        add_header X-Echo-Method "$request_method";
        add_header X-Echo-Authorization "a=$http_authorization";
        add_header X-Echo-Cookie "c=$http_cookie";
        add_header X-Echo-Real-Ip "$http_x_real_ip";
        add_header X-Echo-Forwarded-For "$http_x_forwarded_for";
        add_header Cache-Control "public, max-age=60";
        add_header ETag '"v1"';
        add_header Set-Cookie "session=must-not-leave";
        return 200 "{}";
    }
}
"""


def docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def available():
    if shutil.which("docker") is None or not ANSIBLE_PLAYBOOK.exists():
        return False
    return docker("image", "inspect", IMAGE, check=False).returncode == 0 or \
        docker("pull", "-q", IMAGE, check=False).returncode == 0


@unittest.skipUnless(available(), f"needs Docker, {IMAGE} and the controller's virtualenv (make setup)")
class PublicReadsVhost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        conf = tmp / "conf.d"
        conf.mkdir()
        tls = tmp / "tls"
        tls.mkdir()
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                        f"/CN={READS}", "-addext", f"subjectAltName=DNS:{READS},DNS:{API}",
                        "-keyout", str(tls / "key.pem"), "-out", str(tls / "cert.pem")],
                       capture_output=True, check=True)
        tls.chmod(0o755)
        for name in ("key.pem", "cert.pem"):
            (tls / name).chmod(0o644)

        suffix = uuid.uuid4().hex[:8]
        cls.networks = [f"terra-reads-cf-{suffix}", f"terra-reads-other-{suffix}"]
        for network in cls.networks:
            docker("network", "create", network)
        cloudflare_subnet = json.loads(docker("network", "inspect", cls.networks[0]).stdout)[0]["IPAM"]["Config"][0]["Subnet"]
        # What the cloudflare_real_ip role writes, with the first network standing in for Cloudflare's ranges.
        (tls / "real-ip.conf").write_text(
            f"set_real_ip_from {cloudflare_subnet};\nreal_ip_header CF-Connecting-IP;\nreal_ip_recursive on;\n")
        (tls / "real-ip.conf").chmod(0o644)
        (conf / "stub-api.conf").write_text(STUB_API)

        overrides = {
            "terra_api_domain": API,
            "terra_api_public_reads_domain": READS,
            "terra_api_public_scheme": "https",
            "terra_api_listen_ipv6": False,
            "terra_api_tls_certificate": "/etc/nginx/tls/cert.pem",
            "terra_api_tls_certificate_key": "/etc/nginx/tls/key.pem",
            "terra_api_public_reads_tls_certificate": "/etc/nginx/tls/cert.pem",
            "terra_api_public_reads_tls_certificate_key": "/etc/nginx/tls/key.pem",
            "terra_api_public_reads_real_ip_snippet": "/etc/nginx/tls/real-ip.conf",
        }
        (tmp / "vars.json").write_text(json.dumps(overrides))
        playbook = tmp / "render.yml"
        playbook.write_text(f"""
- hosts: localhost
  connection: local
  gather_facts: false
  vars_files: [{ROLE}/defaults/main.yml]
  tasks:
    - ansible.builtin.template:
        src: "{ROLE}/templates/{{{{ item.src }}}}"
        dest: "{conf}/{{{{ item.dest }}}}"
        mode: "0644"
      loop:
        - {{src: nginx-vhost.conf.j2, dest: {API}.conf}}
        - {{src: nginx-public-reads-vhost.conf.j2, dest: {READS}.conf}}
""")
        rendered = subprocess.run([str(ANSIBLE_PLAYBOOK), "-i", "localhost,", str(playbook), "-e", f"@{tmp / 'vars.json'}"],
                                  cwd=ROOT, capture_output=True, text=True, check=False)
        if rendered.returncode != 0:
            cls.tearDownClass()
            raise AssertionError(f"rendering failed:\n{rendered.stdout}\n{rendered.stderr}")
        cls.public_conf = (conf / f"{READS}.conf").read_text()

        cls.container = f"terra-reads-nginx-{suffix}"
        docker("run", "-d", "--name", cls.container, "--network", cls.networks[0],
               "-v", f"{conf}:/etc/nginx/conf.d:ro", "-v", f"{tls}:/etc/nginx/tls:ro", IMAGE)
        docker("network", "connect", cls.networks[1], cls.container)
        addresses = json.loads(docker("inspect", cls.container).stdout)[0]["NetworkSettings"]["Networks"]
        cls.via_cloudflare = addresses[cls.networks[0]]["IPAddress"]
        cls.around_cloudflare = addresses[cls.networks[1]]["IPAddress"]
        for _ in range(50):
            if docker("exec", cls.container, "curl", "-sk", "-o", "/dev/null", "https://127.0.0.1/", check=False).returncode == 0:
                break
            subprocess.run(["sleep", "0.2"], check=True)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "container", None):
            docker("rm", "-f", cls.container, check=False)
        for network in getattr(cls, "networks", []):
            docker("network", "rm", network, check=False)
        cls.tmp.cleanup()

    def request(self, path, method="GET", address=None, host=READS, headers=None, port=443):
        if port == 443:
            connection = http.client.HTTPSConnection(address or self.via_cloudflare, 443, timeout=10,
                                                     context=ssl._create_unverified_context())
        else:
            connection = http.client.HTTPConnection(address or self.via_cloudflare, port, timeout=10)
        sent = {"Host": host}
        sent.update(headers if headers is not None else {"CF-Connecting-IP": "203.0.113.7"})
        connection.request(method, path, headers=sent)
        response = connection.getresponse()
        response.read()
        connection.close()
        return response

    def test_configuration_is_valid(self):
        result = docker("exec", self.container, "nginx", "-t", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_reads_pass_with_the_client_address_and_nothing_of_the_user(self):
        for path in PUBLIC_PATHS:
            with self.subTest(path=path):
                response = self.request(path + "?lang=pl&lat=49.18&lng=20.08", headers={
                    "CF-Connecting-IP": "203.0.113.7", "Authorization": "Bearer user-token",
                    "Cookie": "session=user", "X-Real-IP": "198.51.100.1", "X-Forwarded-For": "198.51.100.1"})
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("X-Echo-Uri"), path + "?lang=pl&lat=49.18&lng=20.08")
                self.assertEqual(response.getheader("X-Echo-Real-Ip"), "203.0.113.7")
                self.assertEqual(response.getheader("X-Echo-Forwarded-For"), "203.0.113.7")
                self.assertEqual(response.getheader("X-Echo-Authorization"), "a=")
                self.assertEqual(response.getheader("X-Echo-Cookie"), "c=")
                self.assertIsNone(response.getheader("Set-Cookie"))
                # The API's own caching headers, unchanged; no Vary but gzip's (the language is in the query).
                self.assertEqual(response.getheader("Cache-Control"), "public, max-age=60")
                self.assertEqual(response.getheader("ETag"), '"v1"')
                self.assertNotIn("Accept-Language", response.getheader("Vary") or "")
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "*")
                self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                self.assertIn("max-age=", response.getheader("Strict-Transport-Security") or "")

    def test_head_is_answered(self):
        self.assertEqual(self.request("/api/bulletins", method="HEAD").status, 200)

    def test_user_data_and_every_other_path_are_not_found(self):
        for path in REFUSED_PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.request(path).status, 404)

    def test_the_direct_name_still_serves_the_user_data(self):
        # The stand-in answers /api/me, so the 404s above are the public vhost's.
        response = self.request("/api/me", host=API, headers={"Authorization": "Bearer user-token"})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("X-Echo-Authorization"), "a=Bearer user-token")
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_dot_segments_reach_the_api_normalised(self):
        response = self.request("/api/bulletins/zones/../../search?q=Rysy")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("X-Echo-Uri"), "/api/search?q=Rysy")

    def test_only_reads(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                self.assertEqual(self.request("/api/bulletins", method=method).status, 405)

    def test_cors_preflight(self):
        response = self.request("/api/bulletins/zones", method="OPTIONS", headers={
            "CF-Connecting-IP": "203.0.113.7", "Origin": "https://terra.test",
            "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "if-none-match"})
        self.assertEqual(response.status, 204)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "*")
        self.assertIn("GET", response.getheader("Access-Control-Allow-Methods"))
        self.assertIn("If-None-Match", response.getheader("Access-Control-Allow-Headers"))
        self.assertIsNone(response.getheader("X-Echo-Uri"))
        self.assertEqual(self.request("/api/me", method="OPTIONS").status, 404)

    def test_requests_around_cloudflare_are_refused(self):
        for headers in ({}, {"CF-Connecting-IP": "203.0.113.7"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/api/capabilities", address=self.around_cloudflare, headers=headers).status, 403)

    def test_a_cloudflare_peer_without_the_header_is_refused(self):
        self.assertEqual(self.request("/api/capabilities", headers={}).status, 403)

    def test_the_host_itself_is_let_in(self):
        result = docker("exec", self.container, "curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}",
                        "-H", f"Host: {READS}", "https://127.0.0.1/api/capabilities", check=False)
        self.assertEqual(result.stdout, "200")

    def test_http_redirects_to_https(self):
        response = self.request("/api/bulletins", port=80)
        self.assertEqual(response.status, 301)
        self.assertEqual(response.getheader("Location"), f"https://{READS}/api/bulletins")

    def test_the_trust_in_cloudflare_stays_in_the_public_server(self):
        # The snippet is included once, inside the public-reads server, never at http level for every vhost.
        self.assertEqual(self.public_conf.count("include /etc/nginx/tls/real-ip.conf;"), 1)
        before_server = self.public_conf.split("server {", 1)[0]
        self.assertNotIn("real-ip.conf", before_server)


@unittest.skipUnless(ANSIBLE_PLAYBOOK.exists(), "needs the controller's virtualenv (make setup)")
class ApiEnvironment(unittest.TestCase):
    """The API is told the public reads' name (PUBLIC_READS_BASE, announced as publicReadsBase) only when it is on."""

    def render(self, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "vars.json").write_text(json.dumps({"terra_api_domain": API, **overrides}))
            (tmp / "render.yml").write_text(f"""
- hosts: localhost
  connection: local
  gather_facts: false
  vars_files: [{ROLE}/defaults/main.yml]
  tasks:
    - ansible.builtin.template:
        src: {ROLE}/templates/api.env.j2
        dest: {tmp}/api.env
        mode: "0600"
""")
            result = subprocess.run([str(ANSIBLE_PLAYBOOK), "-i", "localhost,", str(tmp / "render.yml"),
                                     "-e", f"@{tmp / 'vars.json'}"], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            return [line for line in (tmp / "api.env").read_text().splitlines() if line.startswith("PUBLIC_READS_BASE")]

    def test_set_when_the_name_is_on(self):
        self.assertEqual(self.render(terra_api_public_reads_domain=READS), [f"PUBLIC_READS_BASE=https://{READS}"])

    def test_absent_when_it_is_off(self):
        self.assertEqual(self.render(), [])


if __name__ == "__main__":
    unittest.main()
