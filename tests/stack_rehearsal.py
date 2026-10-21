#!/usr/bin/env python3
"""Rehearse the whole terra stack on a stand-in VPS in local containers, with the real playbooks.

A privileged Debian 13 container with systemd and sshd (tests/target/Dockerfile) stands in for a fresh VPS reached as
root with a key; Ansible drives it over SSH on a loopback port, as it would a real host. Docker runs inside it, so the
stack's containers, its firewall and its sshd never touch the machine running the rehearsal. Phases, in order:

  host        playbooks/host.yml: a dry run on the fresh host, the move from root to a named administrator (the
              documented two runs), a repeat with no changes; then SSH (the administrator's key and sudo work, root and
              passwords are refused), UFW, CrowdSec, the kernel, journald and update settings are checked.

GlitchTip and Umami (terra_backend_host.yml's glitchtip and umami tags) and time_sync (which refuses containers) are
left out. Nothing reaches a real host; the containers fetch packages and images from the internet as a new VPS would.

  .venv/bin/python -u tests/stack_rehearsal.py [--phases host] [--keep]
  .venv/bin/python tests/stack_rehearsal.py --clean

Work files are in .rehearsal-stack/ (removed afterwards unless --keep).
"""
import argparse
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
PHASES = ["host"]
RELEASE = "synthetic-stack"
# A database password the terra_backend role accepts (letters, digits, ._~-, 24 or more).
DB_PASSWORD = "rehearsal-only-password-0123456789"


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


def run_phases(phases, ports, inv, terra, web_dist):
    """The phases after host (none yet)."""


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
