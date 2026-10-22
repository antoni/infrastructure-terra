#!/usr/bin/env python3
"""Rehearse the whole terra stack on a stand-in VPS in local containers, with the real playbooks.

A privileged Debian 13 container with systemd and sshd (tests/target/Dockerfile) stands in for a fresh VPS reached as
root with a key; Ansible drives it over SSH on a loopback port, as it would a real host. Docker runs inside it, so the
stack's containers, its firewall and its sshd never touch the machine running the rehearsal. Phases, in order:

  host        playbooks/host.yml: a dry run on the fresh host, the move from root to a named administrator (the
              documented two runs), a repeat with no changes; then SSH (the administrator's key and sudo work, root and
              passwords are refused), UFW, CrowdSec, the kernel, journald and update settings are checked.
  stack       a synthetic release (with the API's terrain fixture), the tile backend, PostGIS with the migrations, the
              feed workers (reading a local stand-in for a warning service), the API and the web app, deployed by
              tile_backend_host.yml, terra_backend_host.yml and terra_web_host.yml, run again with nothing changed, then
              smoke-tested from outside through the host's firewall and nginx: tiles, the API's health, capabilities,
              bulletins (the database) and a terrain query (the release mount), the web app's page, SPA fallback,
              hashed files, /api; then a second web build and a rollback.
  backup      terra_backend_backup with a local directory standing in for B2: one backup, the weekly check with the
              restore test, the restore test by hand.
  cloudflare  the tile vhost behind Cloudflare: a local stand-in serves Cloudflare's lists (with the rehearsal's
              network in them); a request through "Cloudflare" is answered, a direct one refused, the API not affected.
  monitor     a second container as the monitor host: monitor.yml (Beszel hub, Gatus) probing the stack's names.

GlitchTip and Umami (terra_backend_host.yml's glitchtip and umami tags) and time_sync (which refuses containers) are
left out. Nothing reaches a real host; the containers fetch packages and images from the internet as a new VPS would.

  .venv/bin/python -u tests/stack_rehearsal.py [--phases host,stack,backup,cloudflare,monitor] [--keep]
  .venv/bin/python -u tests/stack_rehearsal.py --reuse --phases backup --keep   # again, on what --keep left
  .venv/bin/python tests/stack_rehearsal.py --clean

The images come from terra (see --terra and docs/rehearsal.md): terra-api, terra-migrate and terra-feed-workers of one
commit, at the tag of terra_api_image in group_vars/terra_backend/vars.yml, saved to .images/ when missing there; the
web app's build from <terra>/apps/web/dist. Work files are in .rehearsal-stack/ (removed afterwards unless --keep).
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".rehearsal-stack"
VENV = ROOT / ".venv/bin"
IMAGE = "infrastructure-terra-target:dev"
NETWORK = "terra-rehearsal"
STACK = "terra-rehearsal-stack"
MONITOR = "terra-rehearsal-monitor"
STUB = "terra-rehearsal-stub"
ADMIN = "terra-admin"
NAMES = {"tiles": "tiles.rehearsal.test", "api": "api.rehearsal.test", "web": "web.rehearsal.test"}
PHASES = ["host", "stack", "backup", "cloudflare", "monitor"]
RELEASE = "synthetic-stack"
# A database password the terra_backend role accepts (letters, digits, ._~-, 24 or more).
DB_PASSWORD = "rehearsal-only-password-0123456789"
API_DB_PASSWORD = "rehearsal-only-api-password-0123456789"


def log(message):
    print(f"\n=== {message}", flush=True)


def run(*args, check=True, capture=False, **kwargs):
    result = subprocess.run([str(a) for a in args], cwd=ROOT, text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.STDOUT if capture else None, **kwargs)
    if check and result.returncode:
        if capture:
            print(result.stdout)
        raise RuntimeError(f"failed ({result.returncode}): {' '.join(str(a) for a in args)}")
    return result


def output(*args):
    return run(*args, capture=True).stdout.strip()


def docker_exec(container, *args, check=True):
    return run("docker", "exec", container, *args, check=check, capture=True)


def write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


# --- Containers ------------------------------------------------------------------------------------------------------

def start_target(name, hostname, publish, memory="2g"):
    ports = []
    for port in publish:
        ports += ["-p", f"127.0.0.1::{port}"]
    run("docker", "run", "-d", "--name", name, "--hostname", hostname, "--network", NETWORK,
        # A small VPS's size, so the rehearsal leaves this machine room for its own services.
        "--memory", memory, "--memory-swap", memory, "--cpus", "2",
        "--privileged", "--cgroupns=host", "-v", "/sys/fs/cgroup:/sys/fs/cgroup:rw",
        # systemd in the container must not reset the host's binfmt table.
        "-v", "/dev/null:/etc/systemd/system/systemd-binfmt.service:ro",
        "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
        # Docker inside needs real file systems for its layers (containerd's snapshotter keeps them in
        # /var/lib/containerd), not the container's overlay.
        "-v", "/var/lib/docker", "-v", "/var/lib/containerd", *ports, IMAGE, capture=True)
    for _ in range(60):
        state = docker_exec(name, "systemctl", "is-system-running", check=False).stdout.strip()
        if state in ("running", "degraded"):
            break
        time.sleep(1)
    else:
        raise RuntimeError(f"{name}: systemd did not start ({state})")
    root_key = (WORK / "keys/root.pub").read_text()
    docker_exec(name, "sh", "-c", f"printf '%s' '{root_key.strip()}' > /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys")
    return {port: int(output("docker", "port", name, str(port)).rsplit(":", 1)[1]) for port in publish}


def container_ip(name):
    return output("docker", "inspect", "-f", f"{{{{(index .NetworkSettings.Networks \"{NETWORK}\").IPAddress}}}}", name)


def cleanup(keep):
    if keep:
        print(f"\nKept: containers {STACK}, {MONITOR}, {STUB}; network {NETWORK}; {WORK}")
        return
    for name in (STACK, MONITOR, STUB):
        run("docker", "rm", "-f", "-v", name, check=False, capture=True)
    run("docker", "network", "rm", NETWORK, check=False, capture=True)
    shutil.rmtree(WORK, ignore_errors=True)


# --- Inventory ---------------------------------------------------------------------------------------------------------

def inventory(ports, monitor_ports=None, user="root"):
    """The rehearsal's inventory, next to links to the repository's group_vars (so they are what is tested) and the
    rehearsal's own values: names, a self-signed certificate, stand-in secrets instead of the vault."""
    inv = WORK / "inventory"
    common = {
        "ansible_host": "127.0.0.1",
        "ansible_python_interpreter": "/usr/bin/python3",
        "ansible_ssh_private_key_file": str(WORK / "keys" / ("admin" if user == ADMIN else "root")),
        "ansible_ssh_common_args": f"-o UserKnownHostsFile={WORK}/known_hosts -o StrictHostKeyChecking=accept-new "
                                   "-o IdentitiesOnly=yes",
        "ansible_user": user,
    }
    stack = dict(common, ansible_port=ports[22], host_base_hostname="stack")
    hosts = {"all": {"children": {
        "tile_backend": {"hosts": {"stack": stack}},
        "terra_backend": {"hosts": {"stack": {}}},
        "terra_web": {"hosts": {"stack": {}}},
        "monitor": {"hosts": {}},
    }}}
    if monitor_ports:
        hosts["all"]["children"]["monitor"]["hosts"]["monitor"] = dict(common, ansible_port=monitor_ports[22],
                                                                       host_base_hostname="monitor")
    write(inv / "hosts.yml", yaml.safe_dump(hosts, sort_keys=False))
    group_vars = inv / "group_vars"
    group_vars.mkdir(parents=True, exist_ok=True)
    for name in ("all/host.yml", "tile_backend.yml", "terra_web.yml", "terra_backend/vars.yml", "monitor/vars.yml"):
        link = group_vars / name
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.exists() and (ROOT / "inventory/group_vars" / name).exists():
            link.symlink_to(ROOT / "inventory/group_vars" / name)
    admin_key = (WORK / "keys/admin.pub").read_text().strip()
    # zz-: a group's files load in name order and the last wins, so these override the repository's.
    write(group_vars / "all/zz-rehearsal.yml", yaml.safe_dump({
        "terra_environment": "rehearsal",
        "terra_domain": "rehearsal.test",
        "terra_api_domain": NAMES["api"],
        "terra_web_domain": NAMES["web"],
        "terra_tiles_domain": NAMES["tiles"],
        "terra_firebase_project_id": "terra-rehearsal",
        "ssh_hardening_admins": [{"name": ADMIN, "authorized_keys": [admin_key]}],
        "reverse_proxy_email": "rehearsal@rehearsal.test",
        # The provider's image would hand over a certificate the same way; Let's Encrypt can't reach a container.
        "reverse_proxy_certificate_mode": "manual",
        "reverse_proxy_manage_certificates": False,
        "reverse_proxy_ssl_certificate": "/etc/ssl/terra-rehearsal/cert.pem",
        "reverse_proxy_ssl_certificate_key": "/etc/ssl/terra-rehearsal/key.pem",
        # The stand-in Cloudflare lists (cloudflare phase); before that the role's shipped copy is used.
        "cloudflare_real_ip_update_on_run": False,
        "unattended_upgrades_only_on_ac_power": False,
    }, sort_keys=False))
    write(group_vars / "terra_backend/zz-rehearsal.yml", yaml.safe_dump({
        "vault_terra_backend_postgres_password": DB_PASSWORD,
        "vault_terra_backend_feeds_contact": "rehearsal@rehearsal.test",
        "terra_backend_migrate_image": f"terra-migrate:{terra_tag()}",
        "terra_backend_feed_workers_image": f"terra-feed-workers:{terra_tag()}",
        "terra_glitchtip_enabled": False,
        "terra_umami_enabled": False,
        "terra_backend_feeds_providers_file": str(WORK / "providers.yaml"),
        # Telemetry for the apps (unset by default): checked in /api/capabilities, and the real-user measurements line.
        "terra_api_telemetry_performance_sample_rate": 0.25,
        "terra_api_telemetry_min_level": "warning",
        "terra_api_telemetry_error_dsn": "https://rehearsal-key@glitchtip.rehearsal.test/1",
        # The services' own database users (terra's migration 00013).
        "vault_terra_api_database_password": API_DB_PASSWORD,
        "vault_terra_feeds_database_password": "rehearsal-only-feeds-password-0123456789",
    }, sort_keys=False))
    return inv / "hosts.yml"


def playbook(inv, name, *extra, expect_unchanged=False, check_mode=False):
    skip = "time"
    if "--skip-tags" in extra:
        index = extra.index("--skip-tags")
        skip += "," + extra[index + 1]
        extra = extra[:index] + extra[index + 2:]
    args = [VENV / "ansible-playbook", "-i", inv, f"playbooks/{name}", "--skip-tags", skip,
            "-e", f"@{WORK / 'tile-vars.yml'}"]
    if check_mode:
        args.append("--check")
    result = run(*args, *extra, capture=True, env=dict(os.environ, ANSIBLE_FORCE_COLOR="0",
                                                       ANSIBLE_HOST_KEY_CHECKING="False"))
    recap = [line for line in result.stdout.splitlines() if " ok=" in line and "failed=" in line]
    print("\n".join(recap))
    if expect_unchanged and any(" changed=0 " not in line for line in recap):
        print(result.stdout[-20000:])
        raise AssertionError(f"{name}: a repeat run changed the host")
    return result.stdout


# --- Checks ----------------------------------------------------------------------------------------------------------

def ssh(port, user, *command, key=None, check=True):
    key = key or ("admin" if user == ADMIN else "root")
    # One connection for all the checks, as Ansible does: UFW refuses a seventh new connection within 30 seconds.
    return run("ssh", "-p", port, "-i", WORK / "keys" / key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
               "-o", "ControlMaster=auto", "-o", f"ControlPath={WORK}/ssh-%r@%p", "-o", "ControlPersist=120",
               "-o", f"UserKnownHostsFile={WORK}/known_hosts", "-o", "StrictHostKeyChecking=accept-new",
               "-o", "ConnectTimeout=10", f"{user}@127.0.0.1", *command, check=check, capture=True)


def curl(ports, name, path, *extra, scheme="https"):
    """A request to the stack's nginx from outside the host, through its firewall: -w prints the status last."""
    port = ports[443 if scheme == "https" else 80]
    return run("curl", "-sk", "--max-time", "20", "--resolve", f"{name}:{port}:127.0.0.1", *extra,
               "-w", "\n%{http_code}", f"{scheme}://{name}:{port}{path}", capture=True, check=False).stdout


def status(response):
    return int(response.rsplit("\n", 1)[1])


def expect(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"PASS: {message}")


def check_host(ports):
    log("Checks: SSH, firewall, CrowdSec, kernel, logs, updates")
    expect(ssh(ports[22], ADMIN, "sudo", "-n", "true", check=False).returncode == 0,
           "the administrator logs in with the key and has sudo")
    denied = ssh(ports[22], "root", "true", check=False)
    expect(denied.returncode != 0 and "Permission denied" in denied.stdout, "root is refused, even with its key")
    methods = run("ssh", "-p", ports[22], "-o", "BatchMode=yes", "-o", "PubkeyAuthentication=no",
                  "-o", "PreferredAuthentications=password,keyboard-interactive", "-o", f"UserKnownHostsFile={WORK}/known_hosts",
                  f"{ADMIN}@127.0.0.1", "true", check=False, capture=True)
    expect(methods.returncode != 0 and "Permission denied (publickey)" in methods.stdout,
           "sshd offers no password login (publickey only)")
    effective = ssh(ports[22], ADMIN, "sudo", "sshd", "-T").stdout
    for setting in ("permitrootlogin no", "passwordauthentication no", f"allowusers {ADMIN}", "kbdinteractiveauthentication no"):
        expect(setting in effective, f"sshd -T: {setting}")
    ufw = ssh(ports[22], ADMIN, "sudo", "ufw", "status", "verbose").stdout
    expect("Status: active" in ufw and "Default: deny (incoming), allow (outgoing), deny (routed)" in ufw,
           "UFW is on: incoming and routed denied by default")
    for port, action in (("22", "LIMIT IN"), ("80", "ALLOW IN"), ("443", "ALLOW IN")):
        expect(re.search(rf"^{port}/tcp\s+{action}\s+Anywhere", ufw, re.M), f"UFW: {port}/tcp {action} from anywhere")
    rules = [line for line in ufw.splitlines() if " IN " in line and "(v6)" not in line]
    expect(len(rules) == 3, f"UFW allows nothing else ({len(rules)} IPv4 rules)")
    for unit in ("crowdsec", "crowdsec-firewall-bouncer", "nginx", "docker", "ssh"):
        expect(ssh(ports[22], ADMIN, "systemctl", "is-active", unit, check=False).stdout.strip() == "active", f"{unit} runs")
    expect(ssh(ports[22], ADMIN, "test", "-f", "/etc/sysctl.d/60-sysctl-baseline.conf", check=False).returncode == 0,
           "the kernel settings file is written (a container applies none)")
    journald = ssh(ports[22], ADMIN, "systemd-analyze", "cat-config", "systemd/journald.conf").stdout
    expect("SystemMaxUse=500M" in journald, "journald is bounded")
    expect(ssh(ports[22], ADMIN, "systemctl", "is-enabled", "apt-daily-upgrade.timer", check=False).stdout.strip() == "enabled",
           "automatic security updates are scheduled")


# --- Phases ----------------------------------------------------------------------------------------------------------

def phase_host(ports):
    inv = inventory(ports)
    # Without ssh and crowdsec, whose first-install dry runs fail in the shared roles: ssh_hardening cannot install the
    # keys of an administrator it has not created (ansible.posix.authorized_key in check mode), crowdsec checks the
    # fingerprint of a key it did not download (docs/host-roles.md, "Dry runs").
    log("host.yml in check mode on the fresh host (without the ssh and crowdsec tags)")
    playbook(inv, "host.yml", "--skip-tags", "ssh,crowdsec", check_mode=True)
    log("host.yml as root, keeping root's key login for the move (docs/host-roles.md, first run)")
    playbook(inv, "host.yml", "-e", "ssh_hardening_permit_root_login=prohibit-password",
             "-e", '{"ssh_hardening_allow_users_extra": ["root"]}')
    expect(ssh(ports[22], ADMIN, "sudo", "-n", "true", check=False).returncode == 0,
           "after the first run the administrator logs in with the key and has sudo")
    inv = inventory(ports, user=ADMIN)
    log("host.yml as the administrator: root's login goes")
    playbook(inv, "host.yml")
    log("host.yml again: nothing changes")
    playbook(inv, "host.yml", expect_unchanged=True)
    log("host.yml in check mode on the configured host: every role, nothing to change")
    playbook(inv, "host.yml", check_mode=True, expect_unchanged=True)
    log("The Cloudflare-only firewall is refused on a host that also serves the API and the web app")
    refused = run(VENV / "ansible-playbook", "-i", inv, "playbooks/host.yml", "--tags", "base", "--check",
                  "-e", "terra_firewall_cloudflare_only=true", capture=True, check=False)
    expect(refused.returncode != 0 and "terra_firewall_cloudflare_only would close 80 and 443" in refused.stdout,
           "terra_firewall_cloudflare_only is refused where the API is served")
    check_host(ports)
    return inv


def terra_tag():
    """The API's tag in group_vars/terra_backend/vars.yml: the rehearsal runs the migrations and feed workers of the same
    terra commit with it (the deployment's own migrate and feed-worker tags may lag behind, by design)."""
    variables = yaml.safe_load((ROOT / "inventory/group_vars/terra_backend/vars.yml").read_text())
    return variables["terra_api_image"].split(":", 1)[1]


def save_images(terra):
    """docker save archives in .images/ for the rehearsal's images, as the roles load them."""
    tag = terra_tag()
    for image in (f"terra-migrate:{tag}", f"terra-feed-workers:{tag}", f"terra-api:{tag}"):
        archive = ROOT / ".images" / f"{image.replace(':', '-')}.tar.gz"
        if archive.exists():
            continue
        if run("docker", "image", "inspect", image, check=False, capture=True).returncode:
            raise RuntimeError(f"{image} is not on this machine: build it in {terra} (docs/rehearsal.md, 'Images')")
        log(f"Saving {image} to {archive.relative_to(ROOT)}")
        archive.parent.mkdir(exist_ok=True)
        run("sh", "-c", f"docker save {image} | pigz -c > {archive}.part && mv {archive}.part {archive}")


def stub_files(stub_ip):
    """A stand-in warning service for the feed workers, on the rehearsal network. Without zones: the feed workers take
    those only from an https base pinned to a commit (gitlab.com's EAWS repository), and nothing here may reach it."""
    write(WORK / "stub/terms", "Rehearsal stand-in\n")
    # Approved, so the API would serve its bulletins: it publishes nothing real (every bulletin URL is a 404, as before
    # a season starts, and the poll succeeds with nothing in force).
    providers = {"providers": [{
        "id": "rehearsal", "name": "Rehearsal stand-in for a warning service", "adapter": "caaml-files",
        "homepage": f"http://{stub_ip}:8000/", "terms": f"http://{stub_ip}:8000/terms", "status": "approved",
        "languages": ["sk", "en"], "timezone": "Europe/Bratislava", "season": {"from": "11-01", "until": "05-15"},
        "covers": ["SK"], "interval": "15m",
        "file_url": f"http://{stub_ip}:8000/bulletins/{{date}}/{{date}}_SK_{{lang}}_CAAMLv6_2022.json",
        "page_url": f"http://{stub_ip}:8000/bulletin/{{date}}",
        "attribution": {"en": "Rehearsal", "pl": "Rehearsal", "sk": "Rehearsal"},
    }]}
    write(WORK / "providers.yaml", yaml.safe_dump(providers, sort_keys=False))
    run("docker", "cp", f"{WORK / 'stub'}/.", f"{STUB}:/srv/")


# The API's own terrain fixture (terra: apps/api/internal/terrain/testdata): three small analysis COGs and a point whose
# values were computed independently of the API (terrain_test.go).
TERRAIN_POINT = {"lat": 49.203165636, "lng": 20.032131228, "elevation": 1896.7946, "slope": 32.5, "aspect": 90}


def add_terrain_fixture(release, terra):
    """Adds the API's terrain fixture to the synthetic release, so the API's terrain query reads a real COG through the
    read-only release mount."""
    source = terra / "apps/api/internal/terrain/testdata/release"
    fixture = json.loads((source / "manifest.json").read_text())
    for path in fixture["files"]:
        target = release / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source / path, target)
    manifest = json.loads((release / "manifest.json").read_text())
    manifest["datasets"] = fixture["datasets"]
    (release / "manifest.json").write_text(json.dumps(manifest, indent=2))


def phase_stack(ports, inv, terra, web_dist, original_web_dist):
    log("A synthetic release on the host, as terrain-platform's would be copied there")
    fixture_cog = f"/opt/mountain_tile_backend/releases/{RELEASE}/analysis/terrain-analysis/fd40bc12b0c2.tif"
    if docker_exec(STACK, "test", "-f", fixture_cog, check=False).returncode:
        shutil.rmtree(WORK / "releases", ignore_errors=True)
        run(VENV / "python", "tests/rehearsal.py", "--fixture-root", WORK / "releases", "--release", RELEASE, capture=True)
        add_terrain_fixture(WORK / "releases" / RELEASE, terra)
        ssh(ports[22], ADMIN, "sudo", "mkdir", "-p", "/opt/mountain_tile_backend/releases")
        run("sh", "-c", f"tar -C {WORK / 'releases'} -c {RELEASE} | docker exec -i {STACK} tar --no-same-owner -C /opt/mountain_tile_backend/releases -x")
    save_images(terra)
    stub_files(container_ip(STUB))

    log("tile_backend_host.yml")
    playbook(inv, "tile_backend_host.yml")
    log("terra_backend_host.yml (without GlitchTip and Umami)")
    playbook(inv, "terra_backend_host.yml")
    log("terra_web_host.yml")
    playbook(inv, "terra_web_host.yml", "-e", f"terra_web_build_dir={web_dist}")
    log("All three again: nothing changes")
    for name in ("tile_backend_host.yml", "terra_backend_host.yml", "terra_web_host.yml"):
        extra = ["-e", f"terra_web_build_dir={web_dist}"] if name == "terra_web_host.yml" else []
        # The terra_backend role runs the one-shot migrations on every deploy by design, which is not a change.
        playbook(inv, name, *extra, expect_unchanged=True)

    smoke_stack(ports)
    smoke_web(ports, web_dist)
    web_builds(ports, inv, web_dist, original_web_dist)


def smoke_stack(ports):
    log("Smoke tests from outside the host, through its firewall and nginx: tiles and the API")
    expect(status(curl(ports, NAMES["tiles"], "/healthz")) == 204, "tiles: /healthz through nginx")
    capabilities = curl(ports, NAMES["tiles"], "/api/capabilities")
    expect(status(capabilities) == 200 and json.loads(capabilities.rsplit("\n", 1)[0])["release"] == RELEASE,
           "tiles: the release's capabilities")
    tilejson = json.loads(curl(ports, NAMES["tiles"], f"/releases/{RELEASE}/tilejson/synthetic.json").rsplit("\n", 1)[0])
    tile = tilejson["tiles"][0].replace("{z}/{x}/{y}", "0/0/0")
    expect(status(curl(ports, NAMES["tiles"], tile, "-o", "/dev/null")) == 200, "tiles: a tile")
    expect(status(curl(ports, NAMES["api"], "/healthz")) == 204, "API: /healthz through its vhost")
    redirect = curl(ports, NAMES["api"], "/healthz", "-o", "/dev/null", scheme="http")
    expect(status(redirect) == 301, "API: plain HTTP is redirected")
    api_capabilities = curl(ports, NAMES["api"], "/api/capabilities", "-D", "-")
    body = api_capabilities.rsplit("\n", 1)[0].split("\n\n", 1)[1]
    expect(json.loads(body)["release"] == RELEASE and "telemetry" in json.loads(body),
           "API: the active release's capabilities, with its telemetry settings")
    expect("strict-transport-security" in api_capabilities.lower(), "API: HSTS")
    telemetry = json.loads(body)["telemetry"]
    expect(telemetry == {"minLevel": "warning", "performance": {"sampleRate": 0.25},
                         "errorReports": {"dsn": "https://rehearsal-key@glitchtip.rehearsal.test/1", "sampleRate": 1}},
           f"API: the inventory's telemetry settings reach the capabilities ({telemetry})")
    rum = curl(ports, NAMES["web"], "/api/rum", "-X", "POST", "-H", "Content-Type: application/json", "-o", "/dev/null",
               "--data", '{"client": "web", "locale": "en", "view": "3d", "firstMapPaintMs": 812.5, "tiles": 42}')
    logged = docker_exec(STACK, "docker", "logs", "--since", "2m", "terra_api-api-1").stdout
    expect(status(rum) == 204 and any(" rum " in line and "812.5" in line for line in logged.splitlines()),
           "API: a real-user measurement through the web app's /api is answered 204 and written as one rum log line")
    bulletins = curl(ports, NAMES["api"], "/api/bulletins?lang=en")
    expect(status(bulletins) == 200, "API: bulletins, read from PostGIS over the database's network")
    expect(status(curl(ports, NAMES["api"], "/api/bulletins/zones", "-o", "/dev/null")) == 200, "API: the zones' shapes")
    providers = docker_exec(STACK, "docker", "exec", "terra_backend-postgres-1", "psql", "-U", "terra", "-d", "terra",
                    "-Atc", "SELECT id || ' ' || coalesce(last_fetched_at::text, 'never') FROM feeds.bulletin_providers").stdout
    print(providers)
    expect("rehearsal" in providers, "feed workers: the providers file reached PostGIS (the migrations' schema)")
    sessions = docker_exec(STACK, "docker", "exec", "terra_backend-postgres-1", "psql", "-U", "terra", "-d", "terra", "-Atc",
                           "SELECT string_agg(DISTINCT usename, ',' ORDER BY usename) FROM pg_stat_activity "
                           "WHERE datname = 'terra' AND backend_type = 'client backend' AND pid <> pg_backend_pid()").stdout.strip()
    expect(sessions == "terra_api,terra_feeds", f"the API and the feed workers log in as their own users, not the owner ({sessions})")
    ddl = docker_exec(STACK, "docker", "exec", "-e", f"PGPASSWORD={API_DB_PASSWORD}", "terra_backend-postgres-1", "psql",
                      "-h", "127.0.0.1", "-U", "terra_api", "-d", "terra", "-c", "CREATE TABLE library.rehearsal_probe (id int)",
                      check=False)
    expect(ddl.returncode != 0 and "permission denied" in ddl.stdout, "the API's user may not change the schema")
    health = docker_exec(STACK, "docker", "inspect", "--format", "{{.State.Health.Status}}", "terra_api-api-1").stdout.strip()
    expect(health == "healthy", "API: the image's own health check (api -healthcheck) reports healthy")
    point = curl(ports, NAMES["api"], f"/api/terrain/point?lat={TERRAIN_POINT['lat']}&lng={TERRAIN_POINT['lng']}")
    values = json.loads(point.rsplit("\n", 1)[0]) if status(point) == 200 else {}
    expect(all(abs((values.get(k) or -1e9) - TERRAIN_POINT[k]) < 0.01 for k in ("elevation", "slope", "aspect")),
           f"API: a terrain query reads the release's COGs through the read-only mount ({values})")
    expect(status(curl(ports, NAMES["api"], "/api/me")) == 401, "API: /api/me needs a signed-in user")
    expect(status(curl(ports, NAMES["api"], "/")) == 404, "API: nothing outside /api and /healthz")


def response_headers(response):
    """The header lines of a `curl -D -` response, lower-cased names, the body cut off."""
    head = response.split("\n\n", 1)[0]
    return {line.split(":", 1)[0].strip().lower(): line.split(":", 1)[1].strip() for line in head.splitlines()[1:] if ":" in line}


def smoke_web(ports, web_dist):
    log("Smoke tests from outside the host: the web app")
    page = curl(ports, NAMES["web"], "/", "-D", "-")
    built = json.loads((web_dist / "security-headers.json").read_text())
    for path in ("/", "/pl/map", "/sw.js", "/api/capabilities"):
        sent = response_headers(curl(ports, NAMES["web"], path, "-D", "-", "-o", "/dev/null"))
        expect(all(sent.get(name.lower()) == value for name, value in built.items()),
               f"web: {path} carries exactly the build's security headers (security-headers.json), the CSP included")
    expect(status(page) == 200 and '<div id="root">' in page and "cache-control: no-cache" in page.lower(),
           "web: the page, revalidated on every use")
    expect('<div id="root">' in curl(ports, NAMES["web"], "/pl/map"), "web: the SPA fallback for /{locale}/...")
    asset = next(part.split('"')[0] for part in page.split('src="')[1:] if part.startswith("/assets/"))
    headers = curl(ports, NAMES["web"], asset, "-D", "-", "-o", "/dev/null", "-H", "Accept-Encoding: gzip")
    expect("immutable" in headers and "content-encoding: gzip" in headers.lower(), "web: hashed files cached for good, gzipped")
    module = next(part.split('"')[0] for part in page.split('href="')[1:] if part.startswith("/vendor/"))
    vendor = curl(ports, NAMES["web"], module, "-D", "-", "-o", "/dev/null")
    expect("content-type: application/javascript" in vendor.lower(), "web: MapLibre's .mjs modules as JavaScript")
    expect("cache-control: no-cache" in curl(ports, NAMES["web"], "/sw.js", "-D", "-", "-o", "/dev/null").lower(),
           "web: the service worker is revalidated")
    expect(status(curl(ports, NAMES["web"], "/assets/missing-0000.js", "-o", "/dev/null")) == 404, "web: a missing file is a 404")
    web_api = curl(ports, NAMES["web"], "/api/capabilities")
    expect(status(web_api) == 200 and RELEASE in web_api, "web: /api reaches the API")


def web_builds(ports, inv, web_dist, original_web_dist):
    log("A build whose policy does not allow the tile origin is refused")
    refused = run(VENV / "ansible-playbook", "-i", inv, "playbooks/terra_web_host.yml", "--tags", "web",
                  "-e", f"terra_web_build_dir={original_web_dist}", capture=True, check=False)
    expect(refused.returncode != 0 and "does not allow the tile origin" in refused.stdout and "TILE_ORIGIN=" in refused.stdout,
           "web: a build made without TILE_ORIGIN is refused, with the build command")
    log("A second web build, then the first again (a rollback)")
    page = curl(ports, NAMES["web"], "/")
    asset = next(part.split('"')[0] for part in page.split('src="')[1:] if part.startswith("/assets/"))
    second = WORK / "web-second"
    shutil.rmtree(second, ignore_errors=True)
    shutil.copytree(web_dist, second)
    lazy = WORK / "web-second/assets/rehearsal-second-0000.js"
    lazy.write_text("// only in the second build\n")
    (second / "index.html").write_text((second / "index.html").read_text().replace("</head>", "<!-- second --></head>"))
    second_headers = json.loads((second / "security-headers.json").read_text())
    second_headers["Content-Security-Policy"] += "; upgrade-insecure-requests"
    (second / "security-headers.json").write_text(json.dumps(second_headers))
    playbook(inv, "terra_web_host.yml", "--tags", "web", "-e", f"terra_web_build_dir={second}")
    expect("<!-- second -->" in curl(ports, NAMES["web"], "/"), "web: the second build is served")
    csp = response_headers(curl(ports, NAMES["web"], "/", "-D", "-", "-o", "/dev/null")).get("content-security-policy", "")
    expect(csp.endswith("upgrade-insecure-requests"), "web: the second build's policy went live with it")
    expect(status(curl(ports, NAMES["web"], asset, "-o", "/dev/null")) == 200,
           "web: the first build's hashed files are still served (open tabs keep working)")
    playbook(inv, "terra_web_host.yml", "--tags", "web", "-e", f"terra_web_build_dir={web_dist}")
    expect("<!-- second -->" not in curl(ports, NAMES["web"], "/"), "web: back to the first build")
    csp = response_headers(curl(ports, NAMES["web"], "/", "-D", "-", "-o", "/dev/null")).get("content-security-policy", "")
    expect(not csp.endswith("upgrade-insecure-requests"), "web: and to its policy")
    expect(status(curl(ports, NAMES["web"], "/assets/rehearsal-second-0000.js", "-o", "/dev/null")) == 200,
           "web: the second build's files stay while it is among the kept builds")


def phase_backup(ports, inv):
    log("terra_backend_backup with a local directory standing in for B2")
    backup_vars = WORK / "backup-vars.yml"
    write(backup_vars, yaml.safe_dump({
        "terra_backend_backup_enabled": True,
        "vault_terra_backend_backup_b2_bucket": "rehearsal-bucket",
        "vault_terra_backend_backup_b2_application_key_id": "rehearsal-key-id",
        "vault_terra_backend_backup_b2_application_key": "rehearsal-key",
        "vault_terra_backend_backup_borg_passphrase": "rehearsal-borg-passphrase",
        "terra_backend_backup_b2_verify_remote": False,
        "terra_backend_backup_ntfy_topic": "",
    }))
    playbook(inv, "terra_backend_host.yml", "--tags", "backup", "-e", f"@{backup_vars}")
    # The scripts talk to the remote named b2 in rclone.conf; an alias makes it a directory on the host.
    docker_exec(STACK, "sh", "-c",
                "mkdir -p /srv/b2-stand-in/rehearsal-bucket && printf '[b2]\\ntype = alias\\nremote = /srv/b2-stand-in\\n' > /etc/terra-backend-backup/rclone.conf")
    docker_exec(STACK, "systemctl", "start", "terra-backend-backup.service", check=False)
    state = docker_exec(STACK, "cat", "/var/lib/terra-backend-backup/status/terra-backend").stdout
    print(state)
    expect("state=success" in state, "a backup: pg_dump into Borg, mirrored to the stand-in")
    docker_exec(STACK, "systemctl", "start", "terra-backend-backup-check.service", check=False)
    check = docker_exec(STACK, "cat", "/var/lib/terra-backend-backup/status/terra-backend-check").stdout
    print(check)
    expect("state=success" in check and "restore_test=success" in check,
           "the weekly check: mirror compared, borg check, the latest archive restored with its row counts")
    restore = docker_exec(STACK, "/usr/local/sbin/terra-backend-backup-restore-test", check=False)
    print(restore.stdout[-3000:])
    expect(restore.returncode == 0, "the restore test by hand (docs/backups.md)")


def phase_cloudflare(ports, inv):
    log("The tile vhost behind Cloudflare, with a stand-in for Cloudflare's lists that includes the rehearsal network")
    subnet = output("docker", "network", "inspect", "-f", "{{(index .IPAM.Config 0).Subnet}}", NETWORK)
    gateway = output("docker", "network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", NETWORK)
    stub_ip = container_ip(STUB)
    write(WORK / "stub-cf/ips-v4", f"{subnet}\n198.51.100.0/24\n")
    write(WORK / "stub-cf/ips-v6", "2001:db8::/32\n")
    run("docker", "cp", f"{WORK / 'stub-cf'}/.", f"{STUB}:/srv/cloudflare/")
    cf_vars = WORK / "cloudflare-vars.yml"
    write(cf_vars, yaml.safe_dump({
        "terra_tiles_behind_cloudflare": True,
        "cloudflare_real_ip_urls": {"ipv4": f"http://{stub_ip}:8000/cloudflare/ips-v4",
                                    "ipv6": f"http://{stub_ip}:8000/cloudflare/ips-v6"},
        "cloudflare_real_ip_min_ranges": {"ipv4": 1, "ipv6": 1},
        "cloudflare_real_ip_update_on_run": True,
    }))
    playbook(inv, "tile_backend_host.yml", "--tags", "cloudflare,app", "-e", f"@{cf_vars}")
    # From the controller the requests arrive from the network's gateway, which the stand-in list makes "Cloudflare".
    through = curl(ports, NAMES["tiles"], "/healthz", "-H", "CF-Connecting-IP: 203.0.113.9")
    expect(status(through) == 204, f"tiles: a request through Cloudflare ({gateway}, with CF-Connecting-IP) is answered")
    expect(status(curl(ports, NAMES["tiles"], "/healthz")) == 403, "tiles: a direct request is refused")
    # /healthz is not logged; the capabilities are.
    curl(ports, NAMES["tiles"], "/api/capabilities", "-o", "/dev/null", "-H", "CF-Connecting-IP: 203.0.113.9")
    logged = docker_exec(STACK, "grep", "-c", "^203.0.113.9 ", "/var/log/nginx/access.log", check=False).stdout.strip()
    expect(logged not in ("", "0"), "tiles: nginx logs the client's address, not Cloudflare's")
    expect(status(curl(ports, NAMES["api"], "/healthz", "-H", "CF-Connecting-IP: 203.0.113.9")) == 204,
           "API: not behind Cloudflare, answered directly")
    log("Back to the direct tile vhost")
    playbook(inv, "tile_backend_host.yml", "--tags", "cloudflare,app")
    expect(status(curl(ports, NAMES["tiles"], "/healthz")) == 204, "tiles: direct again")


def phase_monitor(ports, inv_args):
    log("A second container as the monitor host: monitor.yml")
    monitor_ports = start_target(MONITOR, "monitor", [22], memory="1g")
    stack_ip = container_ip(STACK)
    inv = inventory(ports, monitor_ports, user="root")
    monitor_vars = WORK / "monitor-vars.yml"
    write(monitor_vars, yaml.safe_dump({
        # The stack's names resolve to the stack container, and its certificate is self-signed.
        "gatus_extra_hosts": {name: stack_ip for name in NAMES.values()},
        "terra_monitor_tls_insecure": True,
        "beszel_admin_email": "rehearsal@rehearsal.test",
        "beszel_admin_password": "rehearsal-beszel-password",
        "terra_monitor_ntfy_url": "",
        "ssh_hardening_permit_root_login": "prohibit-password",
        "ssh_hardening_allow_users_extra": ["root"],
    }))
    playbook(inv, "monitor.yml", "--limit", "monitor", "-e", f"@{monitor_vars}")
    deadline = time.time() + 180
    while True:
        statuses = docker_exec(MONITOR, "curl", "-s", "http://127.0.0.1:8085/api/v1/endpoints/statuses", check=False).stdout
        try:
            results = {e["name"]: e["results"][-1]["success"] for e in json.loads(statuses) if e.get("results")}
        except (ValueError, KeyError, IndexError):
            results = {}
        if len(results) >= 3 or time.time() > deadline:
            break
        time.sleep(5)
    print(json.dumps(results, indent=2))
    expect(len(results) >= 3 and all(results.values()), "Gatus: the API, the tiles and the web app answer")
    expect(docker_exec(MONITOR, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:8090/api/health").stdout == "200",
           "Beszel's hub answers on loopback")


def web_build_for_rehearsal(web_dist):
    """The web app's build as `TILE_ORIGIN=https://tiles.rehearsal.test pnpm --filter @terra/web build` would make it:
    a copy whose Content-Security-Policy also allows the rehearsal's tile origin (what TILE_ORIGIN adds), so the role's
    check passes as it would for a build made for the deployment."""
    copy = WORK / "web-first"
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(web_dist, copy)
    headers_file = copy / "security-headers.json"
    if headers_file.exists():
        headers = json.loads(headers_file.read_text())
        origin = f"https://{NAMES['tiles']}"
        directives = [d.strip() for d in headers["Content-Security-Policy"].split(";")]
        headers["Content-Security-Policy"] = "; ".join(
            f"{d} {origin}" if d.split(" ", 1)[0] in ("img-src", "connect-src") and origin not in d else d for d in directives)
        headers_file.write_text(json.dumps(headers, indent=2))
    return copy


def run_phases(phases, ports, inv, terra, web_dist):
    if "stack" in phases:
        original_web_dist, web_dist = web_dist, web_build_for_rehearsal(web_dist)
        phase_stack(ports, inv, terra, web_dist, original_web_dist)
    if "backup" in phases:
        phase_backup(ports, inv)
    if "cloudflare" in phases:
        phase_cloudflare(ports, inv)
    if "monitor" in phases:
        phase_monitor(ports, inv)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phases", default=",".join(PHASES), help="comma-separated, from: " + ", ".join(PHASES))
    parser.add_argument("--terra", type=Path, default=ROOT.parent / "terra", help="the terra checkout (images, web build)")
    parser.add_argument("--web-dist", type=Path, help="the web app's build (default <terra>/apps/web/dist)")
    parser.add_argument("--keep", action="store_true", help="leave the containers and work files for inspection")
    parser.add_argument("--clean", action="store_true", help="only remove what a --keep run left")
    parser.add_argument("--reuse", action="store_true",
                        help="run the given phases (not host) on the stand-in a --keep run left, for working on them")
    args = parser.parse_args()
    if args.clean:
        cleanup(False)
        return
    phases = [p for p in args.phases.split(",") if p]
    unknown = set(phases) - set(PHASES)
    if unknown:
        parser.error(f"unknown phases: {', '.join(sorted(unknown))}")
    if args.reuse:
        if "host" in phases:
            parser.error("--reuse runs on a host that has been through the host phase; leave host out")
    elif phases and phases[0] != "host":
        parser.error("the host phase comes first: the others log in as the administrator it creates")
    elif "stack" not in phases and set(phases) & {"backup", "cloudflare", "monitor"}:
        parser.error("the phases after stack need it: they test what it deploys")
    web_dist = (args.web_dist or args.terra / "apps/web/dist").resolve()
    if any(p != "host" for p in phases) and not (web_dist / "index.html").exists():
        parser.error(f"{web_dist} has no web app build: in terra, pnpm --filter @terra/web build")
    started = time.time()
    if args.reuse:
        if not WORK.exists() or run("docker", "inspect", STACK, check=False, capture=True).returncode:
            parser.error("nothing to reuse: run with --keep first")
        ports = {port: int(output("docker", "port", STACK, str(port)).rsplit(":", 1)[1]) for port in (22, 80, 443)}
        run("docker", "rm", "-f", "-v", MONITOR, check=False, capture=True)
        try:
            run_phases(phases, ports, inventory(ports, user=ADMIN), args.terra, web_dist)
            print(f"\nPASS: {', '.join(phases)} in {int(time.time() - started)} s")
        finally:
            cleanup(args.keep)
        return
    if WORK.exists():
        raise RuntimeError(f"{WORK} already exists; inspect/remove it (and the {STACK} containers) before another rehearsal")
    try:
        (WORK / "keys").mkdir(parents=True)
        for key in ("root", "admin"):
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"rehearsal-{key}", "-f", WORK / "keys" / key)
        write(WORK / "tile-vars.yml", yaml.safe_dump({"mountain_tile_backend_require_publishable": False,
                                                       "mountain_tile_backend_activate_release": RELEASE}))
        log("The stand-in VPS")
        run("docker", "build", "-q", "-t", IMAGE, ROOT / "tests/target", capture=True)
        run("docker", "network", "create", NETWORK, capture=True)
        ports = start_target(STACK, "stack", [22, 80, 443])
        # A self-signed certificate for every name, where the provider would have put one.
        cert = WORK / "cert"
        cert.mkdir()
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "7", "-subj", "/CN=rehearsal.test",
            "-addext", "subjectAltName=" + ",".join(f"DNS:{n}" for n in NAMES.values()),
            "-keyout", cert / "key.pem", "-out", cert / "cert.pem", capture=True)
        docker_exec(STACK, "mkdir", "-p", "/etc/ssl/terra-rehearsal")
        run("docker", "cp", f"{cert}/.", f"{STACK}:/etc/ssl/terra-rehearsal/")
        docker_exec(STACK, "chmod", "600", "/etc/ssl/terra-rehearsal/key.pem")
        # The stand-in for the warning service, the EAWS zones and Cloudflare's lists: a plain HTTP file server.
        run("docker", "run", "-d", "--name", STUB, "--network", NETWORK, "--memory", "256m", "--cpus", "0.5",
            "--entrypoint", "python3", IMAGE,
            "-m", "http.server", "8000", "--directory", "/srv", capture=True)
        run_phases(phases, ports, phase_host(ports), args.terra, web_dist)
        print(f"\nPASS: {', '.join(phases)} in {int(time.time() - started)} s")
    finally:
        cleanup(args.keep)


if __name__ == "__main__":
    main()
