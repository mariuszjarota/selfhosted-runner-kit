# Installation

## Prepare the host

Use Debian 12 or Ubuntu 22.04/24.04 with sudo access and outbound TCP 443. A 1 GB VPS can run the panel and one small runner, but builds can exceed memory. Prefer one concurrent job and 2 GB swap. Swap reduces abrupt OOM kills; it is not a replacement for RAM.

~~~bash
sudo apt update && sudo apt full-upgrade -y
sudo reboot
~~~

Allow SSH and HTTPS through the firewall. Adapt the SSH rule to your port before enabling UFW.

~~~bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
~~~

## Install

~~~bash
git clone https://github.com/mariuszjarota/selfhosted-runner-kit.git
cd selfhosted-runner-kit
sudo bash scripts/install.sh
~~~

The script installs Docker from Docker's official APT repository if missing, installs Compose v2, enables Docker, creates swap on systems with at most 2 GiB RAM when no swap is active, asks for a master password and starts the panel. Review scripts before running them on production systems.

## Open the panel

On the VPS browse to http://127.0.0.1:8080. From your workstation, create an SSH tunnel:

~~~bash
ssh -L 8080:127.0.0.1:8080 user@YOUR_SERVER
~~~

Then open http://127.0.0.1:8080 locally. For guided remote access, use the optional [Cloudflare Tunnel guide](REMOTE_ACCESS.md). The tunnel keeps the panel bound to loopback and requires a Cloudflare Access application and policy. Set COOKIE_SECURE=true for HTTPS browser access. Never publish port 8080 directly to the Internet.

## Resource sizing

Default limits: panel 256 MiB, runner 512 MiB, 0.75 CPU, 256 PIDs and one runner maximum. On a 1 GB host use lightweight workflows. Monitor free -h, docker stats and dmesg -T | grep -i oom.


## Scheduled Docker cleanup

The installer enables a weekly systemd timer that runs Docker system prune for resources unused for at least seven days. It does not prune volumes. This cleanup affects the entire Docker host, not only Runner Kit. Install on a dedicated host; if other Docker applications share the machine, disable it with:

~~~bash
sudo systemctl disable --now selfhosted-runner-kit-prune.timer
~~~

## Updates

The installer also enables the host update helper (`selfhosted-runner-kit-update.path`). Updates are manual by default; see [UPDATES.md](UPDATES.md) for policies, the manual procedure and rollback.
