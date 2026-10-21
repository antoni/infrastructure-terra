# Monitoring off the host (playbooks/monitor.yml)

The plan wants uptime monitoring that does not run on the host it watches (terra: `finishing-plan.md`, "Phase 2a →
Deployment and operations": Beszel, Gatus). `playbooks/monitor.yml` puts both on a host of the `monitor` group (a
placeholder, `monitor-1` in `inventory/production.yml`), with the host base (hardening, Docker; no nginx, no public
port). Settings: `inventory/group_vars/monitor/vars.yml`.

## Gatus: is each public name answering?

Gatus probes, every minute, from outside, with TLS verified:

| Check | URL | Conditions |
| --- | --- | --- |
| API health | `https://<api>/healthz` | 204, under 1 s, certificate valid for 14 more days |
| API capabilities | `https://<api>/api/capabilities` | 200, a `release` in the body, certificate |
| Tile origin health | `https://<tiles>/healthz` | 204, under 1 s, certificate (through Cloudflare once it is in front: what users get) |
| Web app | `https://<web>/` | 200, the app's page, certificate |
| Web app's API | `https://<web>/api/capabilities` | 200 (the web vhost's forwarding) |

The names come from the environment (`terra_api_domain`, `terra_tiles_domain`, `terra_web_domain`). A failed
certificate renewal shows two weeks ahead (`terra_monitor_certificate_min_hours`, 336).

Alerts go to an ntfy topic **with an access token**, not to the public `ntfy.sh/telomere-central` the GlitchTip alerts
use today (finishing-plan.md, "Act on now", 4): `terra_monitor_ntfy_url` (`https://ntfy.sh`, or a self-hosted server),
the topic and the token from the vault. Three failures in a row alert, two successes resolve. Without a topic there are no
alerts, only the dashboard.

## Beszel: is each host healthy?

The hub runs on the monitor host; an agent on every terra host (`system_monitoring_agent`, the last play of
`monitor.yml`) reports disk (add the release volume as an extra file system once the host's disks are known), memory,
CPU and the containers' states. Alerts (disk above 80 %, the agent silent, memory) are set in the hub's interface, per
system, with the hub's notification URLs (an `ntfy://` URL).

The hub connects to each agent on port 45876; the agents' firewall opens it to `terra_monitor_networks` only.

## Setting it up (user actions)

1. **A monitor host** with another provider or region than the terra host (so an outage of one is seen from the other),
   Debian 13, in `inventory/production.yml` (`REPLACE_WITH_MONITOR_HOST`).
2. **Its secrets**, in a vault file of its own:

   ```sh
   .venv/bin/ansible-vault create inventory/group_vars/monitor/vault.yml
   # vault_beszel_admin_password: <at least 8 characters>
   # vault_terra_monitor_ntfy_topic: <a private topic name>
   # vault_terra_monitor_ntfy_token: <an ntfy access token that may publish to it>
   ```

   and `terra_monitor_admin_email` (Beszel's first administrator) in `group_vars/monitor/vars.yml` or the inventory.
3. Run `monitor.yml`. Open the hub (`ssh -L 8090:127.0.0.1:8090 <monitor>`, http://localhost:8090), "Add system": copy
   the public key it shows into `system_monitoring_agent_public_key` (group_vars/all; it is not a secret), and the
   monitor host's address into `terra_monitor_networks`. Run `monitor.yml` again (it deploys the agents) and the host
   playbooks' `firewall` tag (it opens 45876 to the monitor). Finish "Add system" with each host's address and port
   45876.
4. Gatus's dashboard: `ssh -L 8085:127.0.0.1:8085 <monitor>`, http://localhost:8085.

An alternative the user may prefer: Gatus already runs on vps1 and Beszel's hub on genesis (the shared roles' README
mentions them). The checks above can be added there (`gatus_endpoints`) instead of a new host; then `monitor.yml` is only
needed for the agents.

## Verified

`make rehearse-stack`, phase `monitor` (docs/rehearsal.md): a second stand-in host runs `monitor.yml`; Gatus reaches the
stack's API, tile origin and web app through its firewall and nginx (the names resolved by `gatus_extra_hosts`, the
self-signed certificate accepted with `terra_monitor_tls_insecure`, which is for rehearsals only) and every check
passes; Beszel's hub answers on loopback. Not covered: the agents (they need the key from the hub's interface) and
alerts (no ntfy in a rehearsal).
