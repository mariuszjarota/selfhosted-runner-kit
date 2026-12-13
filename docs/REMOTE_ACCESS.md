# Remote administration with Cloudflare Tunnel

Cloudflare Tunnel is an **opt-in** remote-access method. Existing installations remain local-only and keep the panel bound to `127.0.0.1:8080`. The tunnel creates an outbound connection; it does not require opening inbound ports on the server.

> **High-impact service warning:** this panel controls Docker through the host Docker socket. Access to the panel is effectively host-root access. Use a dedicated, patched server and grant access only to trusted administrators.

## Security model

The supported traffic path is:

```text
Administrator browser
  -> HTTPS hostname on Cloudflare
  -> Cloudflare Access application + allow policy
  -> Cloudflare Tunnel
  -> http://127.0.0.1:8080 (panel login + optional TOTP)
  -> Docker socket (inside the panel container only)
```

Only the management panel origin is routed. Do not create public hostnames/routes for Docker TCP (2375/2376), SSH, runner services, SQLite, or container health endpoints. Do not change the Compose port binding to `0.0.0.0`.

Cloudflare Access is mandatory for this deployment method. The application's own master-password login remains enabled and must still be used. Enable TOTP in the panel. Configure an Access allow policy that restricts the hostname to named administrator identities (for example, your organization email domain or an explicit identity allowlist) and require MFA where your identity provider supports it. A tunnel alone is not an authentication policy.

## 1. Prepare Cloudflare

You need a Cloudflare account, a domain whose authoritative DNS zone is active in that account, and an administrator identity provider configured for Cloudflare Access.

1. Sign in to the Cloudflare dashboard and select your account.
2. Open **Networks → Tunnels** (the menu may appear as **Zero Trust → Networks → Tunnels**).
3. Select **Create a tunnel**, choose **Cloudflared**, and give it a recognizable name such as `runner-kit`.
4. Select the Linux server environment only to display the token-based installation instructions. Do not copy or run the suggested service command on the server; the project installer handles the systemd service.
5. Copy the tunnel token. Treat it as a password: anyone holding it may connect a connector to your tunnel.
6. In the tunnel's **Public Hostnames** configuration, add one hostname, for example `runners.example.com`. Set the service type to HTTP and the origin URL to `http://127.0.0.1:8080`. Save the remotely managed tunnel configuration in Cloudflare. Do not add a wildcard or any additional origin routes.

Cloudflare's UI and menu wording can change. Follow the current Cloudflare dashboard labels for creating a Cloudflared tunnel and adding a public hostname.

## 2. Create the Cloudflare Access policy before enabling remote access

1. Open **Zero Trust → Access → Applications**.
2. Add a **Self-hosted** application for the exact hostname configured above.
3. Add an **Allow** policy for the administrator identities who may control this server. Do not use an unrestricted `Everyone` policy.
4. Require your identity provider's MFA, if available.
5. Save the application and policy. Confirm that an unauthenticated browser is denied by Access before continuing.

Do not rely only on an obscure hostname, the tunnel token, or the application's password. Access policy and the application login are both required.

## 3. Enable secure session cookies before starting the tunnel

The public browser connection uses HTTPS at Cloudflare. Set `COOKIE_SECURE=true` in `/opt/selfhosted-runner-kit/.env` and recreate the panel before installing the connector. The origin connection from `cloudflared` to the panel remains HTTP over loopback only:

```bash
sudo sed -i 's/^COOKIE_SECURE=.*/COOKIE_SECURE=true/' /opt/selfhosted-runner-kit/.env
cd /opt/selfhosted-runner-kit
sudo docker compose up -d --force-recreate panel
```

The installation command also checks the effective `.env` setting and refuses to continue when `COOKIE_SECURE=true` is missing.

## 4. Install and start the connector

From the installed project directory on the server:

```bash
cd /opt/selfhosted-runner-kit
sudo bash scripts/remote-access.sh install
```

The script verifies that the panel health endpoint is available on loopback, installs `cloudflared` from Cloudflare's signed APT repository when needed, and prompts for the tunnel token with terminal echo disabled. It asks you to confirm that the Cloudflare Access application is active and blocks unauthenticated access. The token is stored in `/etc/cloudflared/tunnel.token`, owned by root with mode `0600`; the directory is mode `0700`. The token is not written to the repository, shell history, unit file, or service logs.

The script creates a systemd service that starts at boot and restarts after failures. It uses the remotely managed tunnel configuration saved in Cloudflare; no local `config.yml` is created. It does not open firewall ports, alter Compose networking, or create Cloudflare DNS/Access policies. The installed `cloudflared` package receives security updates through normal APT upgrades.

## 5. Verify the deployment

Keep the local origin on loopback. Verify the panel still works locally and that the browser's session cookie has the Secure, HttpOnly and SameSite attributes. Secure cookies require HTTPS in the browser. Do not use HTTP public hostnames.

## 5. Verify the deployment

Run:

```bash
sudo bash scripts/remote-access.sh status
sudo systemctl is-enabled selfhosted-runner-kit-tunnel
sudo systemctl is-active selfhosted-runner-kit-tunnel
curl -fsS http://127.0.0.1:8080/healthz
sudo docker compose -f /opt/selfhosted-runner-kit/compose.yaml ps
```

From a private/incognito browser session:

- Opening the hostname must first show the Cloudflare Access identity challenge.
- An identity not allowed by the policy must be denied.
- An allowed administrator must pass Access and then see the Runner Kit sign-in page.
- Sign in using the panel master password and verify TOTP if enabled.
- Confirm the browser uses HTTPS and session cookies are Secure and HttpOnly.
- Confirm only the intended panel hostname exists in tunnel Public Hostnames.
- Confirm the server does not listen on public TCP ports 8080, 2375 or 2376. The panel remains mapped to `127.0.0.1:8080`.

Do not consider the deployment complete until every check above passes.

## 6. Manage the tunnel

```bash
sudo bash scripts/remote-access.sh status
sudo bash scripts/remote-access.sh start
sudo bash scripts/remote-access.sh stop
sudo bash scripts/remote-access.sh restart
sudo bash scripts/remote-access.sh logs
```

The service is also managed by systemd:

```bash
sudo systemctl status selfhosted-runner-kit-tunnel
sudo journalctl -u selfhosted-runner-kit-tunnel -f
```

## 7. Rotate a leaked or expiring token

1. In Cloudflare, open the tunnel and rotate/regenerate its connector token using the current dashboard action.
2. On the server, run `sudo bash scripts/remote-access.sh rotate` and paste the new token twice at the hidden prompts. The script updates the root-only token file and restarts the connector.
3. Verify that the connector becomes healthy in Cloudflare and that the hostname still works through Access.
4. Only then revoke the old token in Cloudflare if it was not invalidated by rotation.

If a token may have been exposed, rotate it immediately and inspect the tunnel's connector activity. Never paste tokens into issues, chat, shell command arguments, or terminal transcripts.

## 8. Troubleshoot

- **Service fails immediately:** run `sudo bash scripts/remote-access.sh logs`; confirm the token file exists and has owner/mode `root:root 600`.
- **Origin is unavailable:** check `docker compose ps` and `curl -fsS http://127.0.0.1:8080/healthz`.
- **Cloudflare reports no connector:** check outbound DNS and HTTPS connectivity, service status, and token validity.
- **Access denies an administrator:** verify the identity provider, exact hostname, application session, allow policy, and MFA requirements.
- **Login succeeds but the session is lost:** confirm `COOKIE_SECURE=true` and that the browser uses HTTPS.
- **Bad gateway:** verify the public-hostname service points to `http://127.0.0.1:8080`, not the container IP or Docker socket.

Do not solve connectivity problems by binding the panel to all interfaces or exposing Docker TCP.

## 9. Disable or remove remote access

To stop remote access while retaining the local panel:

```bash
sudo bash scripts/remote-access.sh stop
sudo systemctl disable selfhosted-runner-kit-tunnel
```

To remove the local connector service and credential:

```bash
sudo bash scripts/remote-access.sh remove
```

Then, in Cloudflare, delete the tunnel's public hostname route and Access application, and delete the tunnel itself when no longer needed. Revoke its token. Removal on the server does not delete Cloudflare resources. The panel and its data remain installed and locally accessible.

To return to local-only use, you may set `COOKIE_SECURE=false` only when accessing the panel exclusively through localhost/SSH and no HTTPS reverse proxy is in use. Do not weaken cookies while a public hostname remains available.
