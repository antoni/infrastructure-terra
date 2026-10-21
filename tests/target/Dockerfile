# A stand-in for a fresh Debian 13 VPS, for the local rehearsals (tests/stack_rehearsal.py): systemd as PID 1, sshd
# with root allowed by key (as a provider's image hands it over), Python for Ansible, and what Debian's server images
# have of priority "important" that the roles expect (logrotate). Nothing else: the playbooks
# install Docker, nginx and the rest themselves. Run privileged with the cgroup tree mounted (the script does).
FROM debian:trixie-slim@sha256:62bd423aeee912639ca8ee681c2b762cb3e25137e0a92b20be455898a9f034ad
ENV container=docker DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q \
    && apt-get install -yq --no-install-recommends systemd systemd-sysv dbus openssh-server python3 sudo \
       ca-certificates iproute2 curl procps kmod logrotate \
    && rm -rf /var/lib/apt/lists/* \
    # Units a container cannot run, or that touch the machine running it (binfmt is the host's table).
    && systemctl mask systemd-binfmt.service systemd-udevd.service systemd-udev-trigger.service getty.target \
       systemd-logind.service console-getty.service \
    && mkdir -p /root/.ssh && chmod 700 /root/.ssh \
    && rm -f /etc/ssh/ssh_host_*
# Fresh host keys on the first boot, as on a new VPS.
RUN printf '[Unit]\nDescription=SSH host keys\nBefore=ssh.service\nConditionPathExists=!/etc/ssh/ssh_host_ed25519_key\n[Service]\nType=oneshot\nExecStart=/usr/bin/ssh-keygen -A\n[Install]\nWantedBy=multi-user.target\n' \
       > /etc/systemd/system/ssh-host-keys.service \
    && systemctl enable ssh-host-keys.service ssh.service
STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
