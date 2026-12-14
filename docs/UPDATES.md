# Updates

Self-hosted Runner Kit has an **Update Manager**: the dashboard shows the installed version,
checks GitHub Releases for newer stable releases and, only with your approval, asks a small
host-side updater to install one. The updater backs everything up first, verifies the new
version is healthy and rolls back automatically if it is not.

## How it works

| Part | Where it runs | Role |
|---|---|---|
| Update Manager (`app/updates.py`) | dashboard container | Detects versions, applies the policy, writes an update **request**, shows status and history. It cannot install anything. |
| Updater (`scripts/updater.py`) | host, as root, started by `selfhosted-runner-kit-update.path` | Re-validates the request against GitHub, downloads and verifies the release, backs up, switches, health-checks and rolls back. Standard library only. |
| Release workflow (`.github/workflows/release.yml`) | GitHub Actions | Builds `selfhosted-runner-kit-<version>.tar.gz` and `SHA256SUMS` for each pushed `v*` tag. |

The dashboard container never replaces itself and the updater never touches runner containers:
only the `panel` service is rebuilt and recreated.

### Versions

The installed version is the packaged `VERSION` file (also visible at `/api/status`). A checkout
that was not built from a release reports `0.0.0-dev`; it is a development build that ranks below
every release. Versions follow SemVer 2.0.0. Only **published, non-draft, non-prerelease** releases
with a strict `vMAJOR.MINOR.PATCH` tag **and** both assets (`selfhosted-runner-kit-<version>.tar.gz`,
`SHA256SUMS`) are offered. The newest one by SemVer precedence wins, independent of listing order.
Branches and commits are never installed.

### Policies

Configure in the dashboard (Updates card) or with `UPDATE_POLICY` / `UPDATE_CHECK_INTERVAL_HOURS`
in `.env` as defaults. Dashboard values are stored in the database and take precedence.

- `manual` (default): no periodic checks; use **Check for updates** and **Update now**.
- `notify`: periodic checks; one e-mail per new version if SMTP is configured.
- `automatic`: as `notify`, and the panel requests the update itself. It must be enabled
  explicitly (the dashboard asks for confirmation), never auto-replaces a development build, never retries a version
  that already failed, and waits at least one hour between attempts.

Failure e-mails (failed, rolled back, rollback failed) are sent by the host updater with the
`SMTP_*` settings from `.env`. Updates are never started by e-mail or by any inbound request.

### What an update does

1. Takes a host-level lock (shared with the weekly Docker cleanup, so it cannot delete the rollback image).
2. Resolves the release from `UPDATE_REPOSITORY`, downloads the tarball and `SHA256SUMS` (HTTPS only, size limits)
   and compares the SHA-256 with `SHA256SUMS` and, when GitHub provides one, the asset digest.
3. Unpacks regular files only (no links, absolute paths or `..`), requires the `VERSION` inside to equal the target
   and rejects a `compose.yaml` that publishes any port beyond `127.0.0.1` or uses privileged/host networking.
4. Creates and **verifies** a backup in `/var/lib/selfhosted-runner-kit/backups/` (root-only, outside the Docker build
   context): code, a copy of `.env`, a consistent SQLite snapshot, and a manifest with checksums and schema version.
   The previous image is tagged `selfhosted-runner-kit:rollback-<version>`.
5. Replaces only the managed code paths (`app scripts systemd docs compose.yaml Dockerfile requirements.txt
   .dockerignore .env.example VERSION README.md LICENSE SECURITY.md CONTRIBUTING.md`). `.env`, `data/` and
   runner containers are never changed.
6. Rebuilds and recreates the `panel` service. The panel applies versioned database migrations at start-up
   (`PRAGMA user_version`); a database written by a newer schema is refused rather than modified.
7. Waits until `/healthz` answers **and** the container reports the target version.
8. On any failure from step 5 on: restores the code, the image tag and — only if the schema version changed —
   the database snapshot (the replaced files are kept in `replaced-databases/`), then restarts the previous version.

Every attempt is recorded in `/var/lib/selfhosted-runner-kit/history.jsonl` (mirrored to the dashboard) with the
previous version, target, timestamps, outcome (`success`, `failed`, `rolled_back`, `rollback_failed`, `skipped`) and
reason. Logs are in `/var/lib/selfhosted-runner-kit/logs/`; secrets from `.env` are masked. The last three backups
are kept. If the host restarts mid-update, the next run of the updater finishes the job: before the switch it records a
failure, afterwards it rolls back.

## Enabling the helper

New installs run `install-helper` automatically. On an existing installation:

~~~bash
sudo mkdir -p /opt/selfhosted-runner-kit
sudo cp -a . /opt/selfhosted-runner-kit/    # from a checkout of the release you want, keeps .env and data/
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py install-helper
~~~

Until the helper exists the dashboard shows how to install it and disables **Update now**.
Installations running a development build (`0.0.0-dev`) can move to the first release the same way.

## Manual procedure

~~~bash
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py status
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py update              # shows target, changes nothing
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py update --yes        # latest stable
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py update --version 1.2.3 --yes
~~~

### Rollback and recovery

~~~bash
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py rollback                       # newest backup
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py rollback --backup <name>
sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py rollback --restore-database   # also restore the DB snapshot
~~~

A manual rollback restores the code and image. If the newer version migrated the database, the command stops and asks for
`--restore-database`, because restoring discards data written since the backup. If the updater reports
`rollback_failed`: read the newest file in `/var/lib/selfhosted-runner-kit/logs/`, then run `rollback` as above. As a last
resort restore by hand from the backup directory: extract `code.tar.gz` into `/opt/selfhosted-runner-kit`, copy `env`
to `.env` (mode 600), copy the snapshot to `data/runner-kit.sqlite3`, and run `docker compose up -d --build panel`.
Runner containers keep running throughout.

## Runner image refresh

`RUNNER_IMAGE_PULL_POLICY` is independent of panel updates. `if-missing` (default) pulls the runner image only when absent
locally. `always` pulls before every new runner is created (falling back to the local image with a warning if the registry
is unreachable). Running runner containers are never replaced; a new image is used by runners created afterwards. Prefer a
version-pinned `RUNNER_IMAGE` tag for reproducibility.

## Publishing a release (maintainers)

Push a tag such as `v1.2.3`. The `Release` workflow runs ruff and pytest, builds the deterministic tarball and
`SHA256SUMS` with `scripts/build_release.py --tag v1.2.3 --output dist` (the version is stamped into the artifact;
the repository `VERSION` stays `0.0.0-dev`) and creates the GitHub release. Tags containing `-` (for example
`v1.3.0-rc.1`) become pre-releases that are never offered. Enable **immutable releases** in the repository settings so
published assets cannot be replaced afterwards.

## Security notes and residual risk

- The dashboard has no way to run code on the host; it can only ask for a version that the updater re-checks.
- Integrity relies on HTTPS to GitHub plus the checksum file stored in the same release; it protects against corrupted
  downloads and tampered assets only to the degree that the release itself is trusted. Whoever can publish releases to
  `UPDATE_REPOSITORY` can ship code that runs as root on update. Restrict write access, protect tags, enable immutable releases.
- Point `UPDATE_REPOSITORY` only at a repository you trust.
