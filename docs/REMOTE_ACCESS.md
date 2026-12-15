# Remote administration with Cloudflare Tunnel

Runner Kit can automatically provision a Cloudflare Tunnel, public hostname, DNS record, and Cloudflare Access application. Remote access is opt-in. A normal installation remains bound to 127.0.0.1:8080 and does not open inbound firewall ports.

> **High-impact service warning:** the panel controls Docker through the host Docker socket. Access to the panel is effectively host-root access. Use a dedicated, patched server and grant access only to trusted administrators.

## What the wizard configures

The supported traffic path is:

    Administrator browser
      -> HTTPS hostname on Cloudflare
      -> Cloudflare Access identity policy + MFA
      -> Cloudflare Tunnel (outbound connector)
      -> http://127.0.0.1:8080 (panel login + optional panel TOTP)
      -> Docker socket (inside the panel container only)

The wizard creates only one ingress rule for the supplied hostname and a terminal http_status:404 fallback. It creates the Cloudflare Access self-hosted application with an exact-email allow policy before publishing the proxied CNAME, so an incomplete setup never routes a public hostname to the panel without Access protection. The application requires Cloudflare MFA (TOTP or security key) and keeps the Runner Kit password login in place. Cloudflare Access MFA and the panel's optional TOTP are separate controls; enable both. It does not expose Docker TCP, runner ports, SSH, SQLite, or the container health endpoint.

## Prerequisites

- Debian 12 or Ubuntu 22.04/24.04 with root/sudo access, systemd, Docker Compose, and outbound HTTPS.
- An active Cloudflare zone for the domain you want to use.
- At least one configured Cloudflare Access identity provider. New Zero Trust organizations use the Cloudflare identity provider by default. If your account has none, add One-time PIN under Zero Trust → Integrations → Identity providers, or configure your organization IdP, then rerun the wizard. One-time PIN is suitable for a small administrator allowlist.
- A Cloudflare API token scoped to the one account and zone. Create it in Cloudflare Dashboard → My Profile → API Tokens → Create Token → Custom token with:

| Scope | Permission |
|---|---|
| Account | Cloudflare Tunnel — Edit |
| Account | Access: Apps and Policies — Edit |
| Account | Access: Organizations, Identity Providers, and Groups — Read |
| Zone (only the selected zone) | Zone — Read |
| Zone (only the selected zone) | DNS — Edit |

Do not use the Global API Key. The wizard needs these permissions to create and verify the tunnel, create the Access application/policy, find the zone, and manage its single CNAME record. The API token is entered with terminal echo disabled, used only in process memory, and never written to disk or passed as a command-line argument.

## Enable during installation

Run the normal installer:

    sudo bash scripts/install.sh

At the end, answer y to “Enable guided Cloudflare Tunnel remote access now?” The wizard then asks for:

1. The Cloudflare zone, such as example.com.
2. The public hostname, such as runners.example.com (it must belong to that zone).
3. The exact administrator email address to allow through Cloudflare Access.
4. The scoped Cloudflare API token (input is hidden).

The wizard derives the account and zone IDs from the active zone and then automatically:

- verifies that an Access identity provider exists and that the hostname has no conflicting DNS record or Access application;
- creates a remotely managed Cloudflare Tunnel and configures its only ingress to http://127.0.0.1:8080;
- creates the Access application with an exact-email allow policy and MFA enabled, then publishes the proxied DNS CNAME only after the policy exists;
- installs cloudflared from Cloudflare's signed APT repository;
- writes the tunnel token and integration metadata under /etc/cloudflared/selfhosted-runner-kit with root-only permissions;
- installs and enables the systemd service, waits for a healthy tunnel, and verifies that the public HTTPS hostname redirects unauthenticated requests to the Cloudflare Access login flow.

The wizard switches COOKIE_SECURE=true and recreates the panel under the setup lock, waits for the local health endpoint, and verifies that the running panel container actually has COOKIE_SECURE=true before provisioning Cloudflare resources. If provisioning fails, it restores the previous .env and panel configuration. Existing DNS records are never overwritten. Newly created Cloudflare resources are rolled back when a later setup step fails; if Cloudflare itself rejects rollback, the error names the resource that needs manual cleanup.

If you choose n, the installation remains local-only. To launch the same wizard later:

    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh install

## Verification

The wizard's automated checks establish that the Cloudflare API accepted the configuration, the tunnel reports healthy, TLS validation succeeds, and an unauthenticated request is sent to the Cloudflare Access login endpoint. This does not authenticate as your administrator or prove a request from a separate physical network; complete the following browser checks before relying on remote access:

1. From a device outside the server's LAN, open https://YOUR_HOSTNAME.
2. Confirm Cloudflare Access prompts for identity authentication and MFA.
3. Confirm the configured administrator email is allowed and an unlisted identity is denied.
4. After Access, confirm the Runner Kit sign-in page appears. Sign in with the panel master password and verify panel TOTP if enabled.
5. In browser developer tools, confirm the session cookie is Secure, HttpOnly, and SameSite=Strict.
6. On the host, run sudo ss -lntup and confirm there is no public listener on 8080, 2375, or 2376. The Compose mapping must remain 127.0.0.1:8080:8080.
7. In Cloudflare Tunnels, confirm only the intended hostname is routed to http://127.0.0.1:8080 and the Access application has the expected exact-email allow policy and MFA settings.

Do not consider the deployment production-ready until both an authorized and an unauthorized identity have been tested from outside the LAN. Do not solve connectivity problems by binding the panel to all interfaces or exposing Docker TCP.

## Manage the connector

    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh status
    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh start
    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh stop
    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh restart
    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh logs
    sudo systemctl status selfhosted-runner-kit-tunnel
    sudo journalctl -u selfhosted-runner-kit-tunnel -f

Stop halts the connector until it is started again; the service remains enabled at boot. To disable automatic startup, run sudo systemctl disable --now selfhosted-runner-kit-tunnel.

## Rotate a tunnel token

1. On the server, run `sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh rotate`.
2. Enter a Cloudflare API token with Account → Cloudflare Tunnel → Edit permission at the hidden prompt. The API token is not stored.
3. The command generates a fresh 32-byte tunnel secret and rotates it through the Cloudflare API while the current connector continues serving traffic. After retrieving and atomically storing the new connector token, it stops the local replica, disconnects old tunnel connections, and starts the connector with the new token. Expect a brief interruption while the single replica reconnects; zero-downtime rotation requires multiple replicas. This tunnel is dedicated to Runner Kit: rotation disconnects every replica attached to it, while this integration automatically reinstalls only its local connector.
4. It waits for the tunnel to become healthy, verifies the panel's Secure-cookie runtime setting, and checks that the public hostname redirects unauthenticated HTTPS requests to Cloudflare Access.

If Cloudflare may have accepted the rotation but the replacement token cannot be retrieved and stored, the existing connector is left running to preserve its current connection, but it may not reconnect if that connection drops; rerun `rotate` immediately. If the new token was stored but cleanup fails, the connector is left stopped. In either case, rerun `rotate` with a valid API token to reconcile the connector. Do not paste API or tunnel tokens into issues, chat, shell command arguments, or terminal transcripts.

## Remove remote access

To delete the Cloudflare Access application, DNS record, tunnel, local systemd service, and local credentials together:

    sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh remove

The command asks for a scoped Cloudflare API token with the same permissions used during setup. It removes only the resources recorded in the root-owned Runner Kit state file. If any Cloudflare deletion fails, it retains local state and credentials so cleanup can be retried. The panel and its database remain installed and locally accessible. It then asks whether COOKIE_SECURE=true should be kept for another HTTPS reverse proxy; the default resets it to false and recreates the panel so local HTTP sign-in continues to work.

To stop remote access temporarily without deleting Cloudflare resources, use stop or disable the systemd service. Do not delete /etc/cloudflared/selfhosted-runner-kit/state.json manually; it identifies the exact Cloudflare resources owned by this integration.

### Upgrade from the earlier token-only integration

The earlier PR #4 implementation stored only a tunnel token and did not retain Cloudflare resource IDs. To replace it safely, run sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh remove once to remove the legacy local connector, then delete that old tunnel, public-hostname route, DNS record and Access application in the Cloudflare dashboard. The legacy cleanup deliberately does not guess which Cloudflare objects belong to the server. After that, run the new install wizard. Existing local-only installations need no migration.

## Troubleshooting

- **Zone cannot be found:** verify the zone is active in the selected Cloudflare account and the token has Zone Read for that zone.
- **Access identity provider missing:** configure an Access identity provider (One-time PIN or your organization IdP) before running the wizard.
- **Permission denied:** recreate the API token with the exact account and zone scopes above. Do not broaden it to a Global API Key.
- **Hostname already exists:** choose a different hostname or deliberately remove the existing DNS record/Access app yourself. The wizard never overwrites unrelated resources.
- **Panel origin is unhealthy:** the wizard starts the Compose panel service and polls `/healthz` for up to 180 seconds. On failure it prints the Compose service state and the last 80 panel log lines with common credential formats redacted. Review those diagnostics, then run `cd /opt/selfhosted-runner-kit && sudo docker compose ps --all && sudo docker compose logs --tail=100 panel`; correct the reported Docker, configuration, or application error and rerun `sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh install`. The panel is started if stopped; existing Cloudflare resources are not recreated by a failed local readiness check.
- **Tunnel is not healthy:** inspect sudo bash /opt/selfhosted-runner-kit/scripts/remote-access.sh logs, outbound DNS/HTTPS, and Cloudflare's connector status.
- **Public HTTPS check fails:** wait for DNS propagation, verify the Cloudflare hostname route, and confirm the Access application protects the exact hostname.
- **Browser loops at login:** verify the Access identity provider, allowed email, MFA configuration, and COOKIE_SECURE=true.
- **Bad gateway:** verify the tunnel route points to http://127.0.0.1:8080; never use a Docker socket path or container control endpoint as an origin.

## Security boundaries

- The public hostname is protected by Cloudflare Access and the panel's own authentication. Cloudflare Access is an additional perimeter control, not a replacement for the Runner Kit password.
- Tunnel token and state files are root-owned and mode 0600; /etc/cloudflared/selfhosted-runner-kit is root-owned and mode 0700. Other cloudflared configurations under /etc/cloudflared are left untouched. The Cloudflare API token is not persisted.
- The panel remains loopback-bound. No inbound firewall ports are opened, and the tunnel routes only the panel origin.
- Cloudflare resources are removed only when their IDs are present in the integration's root-owned state file. Existing user DNS records and unrelated Access applications are not changed.
