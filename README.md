# Self-hosted Runner Kit

[![License: GPL-2.0](https://img.shields.io/badge/License-GPL--2.0-blue.svg)](LICENSE) [![CI](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/ci.yml) [![CI failures (main, 30d)](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmariuszjarota%2Fselfhosted-runner-kit%2Fsecurity-status%2Fci-failures.json)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/ci.yml?query=branch%3Amain+is%3Afailure) [![Security workflow](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/security.yml/badge.svg)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/security.yml) [![ClamAV](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmariuszjarota%2Fselfhosted-runner-kit%2Fsecurity-status%2Fclamav.json)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/security.yml) [![Dependency malware](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmariuszjarota%2Fselfhosted-runner-kit%2Fsecurity-status%2Fdependency-malware.json)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/security.yml) [![Dependency vulnerabilities](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fmariuszjarota%2Fselfhosted-runner-kit%2Fsecurity-status%2Fdependency-vulnerabilities.json)](https://github.com/mariuszjarota/selfhosted-runner-kit/actions/workflows/security.yml)

The CI failure count covers failed `push` and manual `workflow_dispatch` runs on `main` in the rolling 30-day UTC window. It refreshes every six hours; `0` means no failures in that window, while `unavailable` means GitHub could not provide a trustworthy current count. Pull-request runs and cancelled or skipped runs are excluded.

A lightweight single-host control panel for containerized GitHub Actions self-hosted runners. Designed for Debian/Ubuntu VPS instances, including low-memory hosts. It uses Docker Engine, SQLite, FastAPI and the myoung34/github-runner image.

> **Security notice:** the application controls the Docker daemon. Treat it as root-equivalent. Keep it bound to localhost, use Cloudflare Access or another authenticated HTTPS perimeter for remote access, use a dedicated host, and never expose the Docker socket or unauthenticated panel to the Internet.

## Features

- One master password (Argon2id), signed HttpOnly session cookie, optional TOTP.
- Add a repository or organization runner using a GitHub PAT; registration tokens are generated just-in-time and are not stored.
- Runner lifecycle and expiry (TTL), manual extension, removal and log viewing.
- Background expiry scheduler and Docker health checks.
- Update Manager: version detection, GitHub Releases checks, manual/notify/automatic policies, checksum-verified host-side updates with backup, health check and automatic rollback.
- SMTP event notifications and optional deduplicated GitHub issue reporting.
- SQLite state, resource limits, Docker health check, backup/uninstall helpers.
- CI tests, ShellCheck, Trivy filesystem scanning, ClamAV antivirus scanning, GuardDog PyPI malware analysis and pip-audit dependency vulnerability checks.
- Automatic GitHub issue creation/update for failed CI and security jobs, with run metadata and deduplication.

## Quick start

Requirements: Debian 12/Ubuntu 22.04+, sudo access, outbound HTTPS, and a DNS name if remote access is needed.

~~~bash
git clone https://github.com/mariuszjarota/selfhosted-runner-kit.git
cd selfhosted-runner-kit
sudo bash scripts/install.sh
~~~

The installer installs the official Docker Engine/Compose plugin when needed, creates swap on small-memory systems when possible, asks for a master password, builds the control image, and starts the service. At the end it offers optional guided Cloudflare Tunnel provisioning: the wizard creates the tunnel, hostname route, DNS record and Cloudflare Access email policy through the API. If declined, the panel remains local-only at http://127.0.0.1:8080. The panel is never published directly on a public interface.

## First runner

1. Create a fine-grained personal access token (PAT) with access to the target repository and Administration: read/write permission. For an organization runner, use an organization-authorized token with the corresponding runner administration permission. See the [GitHub runner documentation](https://docs.github.com/actions/hosting-your-own-runners/managing-self-hosted-runners).
2. Sign in to the panel.
3. Choose repository or organization scope, enter its HTTPS URL, a runner name, the PAT and a TTL, then create the runner.
4. In a workflow, target the runner using its configured label:

~~~yaml
jobs:
  build:
    runs-on: [self-hosted, linux, x64, sk-runner]
    steps:
      - uses: actions/checkout@v4
      - run: echo "Hello from a self-hosted runner"
~~~

The PAT is encrypted at rest in SQLite using TOKEN_ENCRYPTION_KEY, then used for GitHub-side runner removal at TTL expiry. Keep .env (especially this key) private and backed up. Do not use a broad personal token where a narrowly scoped fine-grained PAT or GitHub App is practical.

## Configuration

Copy .env.example to .env only for manual deployments. The installer creates a production .env with a random session secret and an Argon2id password hash. Never commit .env.

The defaults below match both .env.example and the application's Settings defaults. The installer may write secure, installation-specific values.

| Variable | Purpose | Default |
|---|---|---|
| MASTER_PASSWORD_HASH | Argon2id hash (required) | — |
| SESSION_SECRET | Cookie signing secret (required) | — |
| TOKEN_ENCRYPTION_KEY | Fernet key used to encrypt stored GitHub PATs (required) | — |
| COOKIE_SECURE | Secure session cookie; enable when accessing through HTTPS | false |
| SESSION_TTL_HOURS | Session lifetime | 12 |
| DEFAULT_TTL_HOURS | Default runner lifetime | 24 |
| MAX_TTL_HOURS | Maximum runner lifetime | 720 |
| MAX_RUNNERS | Host safety limit | 1 |
| RUNNER_IMAGE | Runner container image | myoung34/github-runner:latest |
| RUNNER_MEMORY_LIMIT | Per-runner memory cap | 512m |
| RUNNER_CPUS | Per-runner CPU limit | 0.75 |
| RUNNER_PIDS_LIMIT | Per-runner process limit | 256 |
| UPDATE_POLICY | `manual`, `notify` or `automatic` update policy | manual |
| UPDATE_CHECK_INTERVAL_HOURS | Hours between periodic release checks | 24 |
| UPDATE_REPOSITORY | GitHub repository whose releases are installed | mariuszjarota/selfhosted-runner-kit |
| RUNNER_IMAGE_PULL_POLICY | `if-missing` or `always` pull of the runner image | if-missing |
| SMTP_* | Optional SMTP delivery settings | disabled |
| GITHUB_ISSUES_ENABLED | Optional issue reporting | false |

See the guides for [installation](docs/INSTALLATION.md), [usage and runner management](docs/USAGE.md), [security and two-factor authentication](docs/SECURITY_AND_2FA.md), [notifications and TTL behavior](docs/NOTIFICATIONS_AND_TTL.md), [remote access with Cloudflare Tunnel](docs/REMOTE_ACCESS.md), [updates, rollback and releases](docs/UPDATES.md), [troubleshooting](docs/TROUBLESHOOTING.md), [security scanning and public scan status](docs/SECURITY_SCANNING.md), and [automatic CI/security failure issues](docs/AUTOMATED_FAILURE_ISSUES.md).

## Architecture and limitations

The panel runs as a single service with persistent SQLite state. It talks to Docker through the mounted Docker socket and to GitHub over HTTPS. Runner containers receive CPU/memory/PID limits, are not privileged, and do not receive the host Docker socket. Docker-in-Docker workflows are therefore not supported by default. A runner job executes repository-controlled code: only attach runners to repositories and workflows you trust.

TTL is a maximum lifetime from creation, not an inactivity detector. On expiry the scheduler attempts GitHub deregistration with the encrypted PAT, then removes the container and workspace. If the PAT is revoked or lacks permission, manual cleanup may still be required in GitHub Settings → Actions → Runners. This release does not provide multi-host scheduling, job-level billing, host RAM/disk threshold alerts, or guaranteed runner idleness detection.

## Development

~~~bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check app tests scripts
shellcheck scripts/*.sh
~~~

## License

Copyright (C) 2026 Mariusz Jarota. This program is distributed under the GNU General Public License version 2. See LICENSE.
