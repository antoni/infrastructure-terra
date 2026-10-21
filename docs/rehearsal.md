# Local rehearsals

Nothing here is verified by CI for now (terra: `finishing-plan.md`, "Act on now", 2): every check runs on this machine.

| Command | What | Time |
| --- | --- | --- |
| `make check` | syntax of every playbook, whitespace | seconds |
| `make lint` | yamllint, ansible-lint at the production profile | under a minute |
| `make test` | the release validator's and pruner's unit tests | seconds |
| `make rehearse` | the tile backend's release lifecycle against the role alone (`tests/rehearsal.py`) | about 2 minutes |
| `make rehearse-host` | the host base on a stand-in VPS (`tests/stack_rehearsal.py --phases host`) | about 25 minutes |

## The stand-in VPS

`tests/target/Dockerfile`: Debian 13 with systemd as PID 1, sshd with root allowed by key (as a provider hands a VPS
over), Python, and `logrotate`, which Debian's server images have. The script runs it privileged, with the cgroup tree
mounted and `/var/lib/docker` and `/var/lib/containerd` on volumes, so Docker runs inside it: the stack's containers, its UFW rules and its sshd
stay inside the container and never touch this machine (which runs services of its own). Ansible reaches it over SSH on
a loopback port, as it would a VPS. A second container from the same image serves
stand-in files to it. Each is capped like a small VPS (the stack 2 GB
and 2 CPUs, the file server 256 MB), so a run leaves this machine room for its own services; run one
rehearsal at a time, and `--clean` after a `--keep`.

What differs from a real host, on purpose:

- `time_sync` refuses containers: the `time` tag is skipped. `sysctl_baseline` writes its file but applies nothing.
- The certificate is self-signed for `tiles.rehearsal.test`, `api.rehearsal.test` (and `web.rehearsal.test`) (manual
  certificate mode, as on the throwaway VPS); Let's Encrypt cannot reach a container.
- The containers fetch packages (Debian, Docker, CrowdSec) and images from
  the internet, as a new VPS would.

## Phases of `tests/stack_rehearsal.py`

1. **host**: `host.yml` in check mode on the fresh host (without the `ssh` and `crowdsec` tags: docs/host-roles.md,
   "Dry runs"); a first run as root keeping root's key login; a run as the new administrator that removes it; a repeat
   with `changed=0`; check mode on the configured host with `changed=0`; the Cloudflare-only firewall refused on a host
   that serves the API. Then: the administrator logs in
   with the key and has sudo; root is refused even with its key; sshd offers only public keys; `sshd -T` has
   `permitrootlogin no`, `passwordauthentication no`, `allowusers terra-admin`; UFW denies incoming and routed traffic by
   default and allows exactly 22 (limited), 80 and 443; CrowdSec and its bouncer, nginx, Docker and sshd run; the
   kernel settings file, journald's limits and the update timer are there.

```sh
.venv/bin/python -u tests/stack_rehearsal.py --phases host --keep                # leave everything for a look
docker exec -it terra-rehearsal-stack bash
.venv/bin/python tests/stack_rehearsal.py --clean                                 # then remove it
```
