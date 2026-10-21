# The host base: hardening every terra host

Rewritten 2026-10-21. The generic host roles listed here on 2026-10-04 as missing now exist in `antoni/roles` and are
pinned (`requirements.yml`); `playbooks/host.yml` applies them, and every host playbook (`tile_backend_host.yml`,
`terra_backend_host.yml`, `terra_web_host.yml`, `monitor.yml`) runs it first, so a host is hardened by the same run
that deploys it. Settings: `inventory/group_vars/all/host.yml`. The rule from before still holds: generic host setup
comes from dedicated roles, never from an application role.

## What runs, in order

| Tag | Role | On this host |
| --- | --- | --- |
| `base` | `host_base` | host name (`host_base_hostname`, per host), `/etc/hosts`, UTC, `C.UTF-8`, Debian's deb822 sources, `ca-certificates` and `gnupg` |
| `ssh` | `ssh_hardening` | named administrators with their keys and sudo; no root login, no passwords, `AllowUsers` = the administrators, post-quantum key exchange first, `LogLevel VERBOSE`; `ssh -L` allowed (the tunnels to GlitchTip, Umami, Beszel, Gatus) |
| `firewall` | `host_firewall` | UFW: incoming and routed traffic denied; SSH rate-limited (from `terra_admin_networks` when set); 80 and 443 on hosts with a vhost; the agent port 45876 from the monitor host only; Docker's published ports kept closed (DOCKER-USER rules) |
| `time` | `time_sync` | chrony with Europe's pool (use the provider's servers once the host is chosen) |
| `sysctl` | `sysctl_baseline` | SYN cookies, strict reverse-path filtering, no redirects or source routing, larger accept queues and port range |
| `logs` | `log_limits` | journald capped (500 MB, 1 GB kept free, a month), nginx's logs rotated daily for 14 days |
| `updates` | `unattended_upgrades` | security updates daily (Docker's repository too), a reboot at 02:30 UTC when one is needed |
| `docker` | `geerlingguy.docker` | Docker Engine and Compose; `daemon.json` with bounded logs and no userland proxy |
| `proxy` | `reverse_proxy` | the shared nginx, on hosts with a vhost (not the monitor host); certificates for every name the host serves (`reverse_proxy_certificates` is derived from its groups) |
| `crowdsec` | `crowdsec` | bans from sshd's journal and nginx's logs, through nftables; never the administrators' networks; tile, terrain, capabilities and hashed-file requests never count towards a ban (a map view looks like a crawler) |

`unattended_upgrades` was not in the first list of roles to wire but is the third priority of the original plan
(security patches); it is on with the role's defaults except the reboot time.

Hardening goes first, so everything installed later is behind it; the intrusion ban goes last, because it reads the logs
of what came before. The tile origin's play then adds `cloudflare_real_ip` (below).

## Administrators

`ssh_hardening_admins` has no default: set it per host or per environment in the inventory (public keys are not
secrets):

```yaml
ssh_hardening_admins:
  - name: antoni
    authorized_keys: ["ssh-ed25519 AAAA... antoni@genesis"]
```

The play refuses to run without one administrator with a key, and the role refuses settings that would lock Ansible
out. `ansible_user` is then that administrator.

### Moving a host that is still reached as root (the rehearsal VPS)

The VPS in `hosts.local.yml` is reached as root with a password (`ansible_password` from the environment). Two runs,
as the role's README describes, with the provider's console at hand:

1. With the administrator in `hosts.local.yml` and still connecting as root, keep root's login for this one run:

   ```sh
   VPS_PASSWORD=... .venv/bin/ansible-playbook -i inventory/hosts.local.yml playbooks/host.yml \
     -e ssh_hardening_password_authentication=true -e ssh_hardening_permit_root_login=yes \
     -e '{"ssh_hardening_allow_users_extra": ["root"]}'
   ```

   (Password logins from Ansible need `sshpass` on the controller.)
2. Log in as the administrator with the key and check `sudo -n true`.
3. In `hosts.local.yml`, set `ansible_user` to the administrator and remove `ansible_password`; run the host playbooks
   again without the overrides: root and password logins are off.

The local rehearsal does the same move with a key for root (`tests/stack_rehearsal.py`, phase `host`).

## The firewall and Cloudflare

The tiles go through Cloudflare once the domain is on it; the API and the web app never do (user data goes straight
to the EU host). So:

- **A tile origin on its own host** sets `terra_firewall_cloudflare_only: true`: 80 and 443 open to Cloudflare's ranges
  only, read from the list `cloudflare_real_ip` keeps (`/etc/cloudflare-ips/ranges.txt`, refreshed daily, the last good
  list kept when a download fails; a path unit applies a change within seconds). Nobody reaches the origin around the
  CDN.
- **A host that also serves the API or the web app** (the MVP's single host) must keep 80 and 443 open to everyone;
  `host.yml` refuses `terra_firewall_cloudflare_only` there. Instead, `terra_tiles_behind_cloudflare: true` makes the
  tile vhost include Cloudflare's real-IP snippet and refuse every request that did not come through Cloudflare (or
  from the host itself, for the role's smoke checks): a 403 for anyone going around the CDN. Only the tile vhost trusts
  `CF-Connecting-IP`; the API and the web app see the connecting address, so a request from a Cloudflare address (a
  Worker) cannot choose the client address they log or limit.

The rehearsal checks both halves with a stand-in for Cloudflare's lists: through "Cloudflare" answered with the client's
address in the log, direct refused, the API unaffected.

Until `terra_tiles_behind_cloudflare` is on, the shipped list only feeds the firewall rule (unused on a combined host).
Per-client rate limiting of the tile vhost needs the real addresses first, and the shared role's rate-limit option
renders a `limit_req off;` that nginx rejects ([shared-role-issues.md](shared-role-issues.md), 4), so it stays off.

## Dry runs

`--check --diff` works on a host that has been set up once (the rehearsal runs it: every role, nothing to change). On a
fresh host, `host.yml` installs two packages even in check mode, `python3-apt` and `python3-debian` (the apt modules need
them to work out their changes, and install them themselves only on a real run), and the dry run must skip two tags,
`--skip-tags ssh,crowdsec`, because of two first-install bugs in the shared roles ([shared-role-issues.md](shared-role-issues.md), 2 and 3):

- `ssh_hardening` cannot install the keys of an administrator it has not created yet (`ansible.posix.authorized_key`
  needs the user, or a `path`, in check mode);
- `crowdsec` reads the fingerprint of the repository key, which check mode did not download (`gpg` on a missing file).

`geerlingguy.docker` reports its packages and service as failed and ignores it in check mode; `log_limits` expects
`logrotate`, which Debian's server images have.

## In containers

`time_sync` refuses to run in a container, and `sysctl_baseline` writes its file without applying it there; the local
rehearsal skips the `time` tag. Everything else runs as on a VPS.

## What is still open

- `terra_admin_networks` is empty: SSH is open to everyone (rate-limited, key-only, CrowdSec watching). List fixed
  addresses or a VPN's exit if you have them.
- The provider's NTP servers, once the provider is chosen.
- HTTP/3 is off (`reverse_proxy_http3_enabled: false`): no vhost listens for QUIC and UDP 443 is closed. Worth measuring
  for the API and the web app on phones.
- `auditd`, swap sizing, and Tailscale for the administrators, when they apply.
