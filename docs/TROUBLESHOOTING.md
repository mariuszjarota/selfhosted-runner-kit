# Troubleshooting

## Panel unavailable

~~~bash
cd /opt/selfhosted-runner-kit
sudo docker compose ps
sudo docker compose logs --tail=200 panel
curl -v http://127.0.0.1:8080/healthz
~~~

Check Docker, .env, SESSION_SECRET (at least 32 characters), Argon2id MASTER_PASSWORD_HASH and port 8080 availability.

## Out of memory

Run free -h, swapon --show, docker stats and dmesg -T | grep -i oom. Reduce MAX_RUNNERS to 1, lower runner memory/CPU limits, use lighter workflows and avoid parallel builds. Swap reduces OOM risk but does not make a 1 GB machine suitable for large compilation workloads.

## Runner does not register

- Confirm the URL is canonical and points to a repository or organization.
- Check PAT expiry, resource owner, repository access and Administration runner permission.
- For organizations, check organization approval and token access.
- Inspect runner logs in the panel or with docker logs CONTAINER.
- Check outbound DNS and HTTPS connectivity to GitHub.

## Runner is online but jobs do not start

Ensure the workflow runs-on labels match the labels configured for the runner. Verify that the runner is online in GitHub Settings → Actions → Runners and that runner-group policies allow the repository.

## Docker errors

~~~bash
sudo systemctl status docker
sudo journalctl -u docker --since "30 minutes ago"
sudo docker info
~~~

Do not make the Docker socket world-writable.

## Backup, restore and uninstall

Run sudo bash /opt/selfhosted-runner-kit/scripts/backup.sh. The archive contains .env and the SQLite database, including secrets and TOTP material. Store it off-host in encrypted storage. Restore only onto a trusted host with root-only permissions.

Run sudo bash /opt/selfhosted-runner-kit/scripts/uninstall.sh to remove the panel and managed runner containers. Docker itself and swap are deliberately left installed.

## Updates

- **"Update helper is not installed"**: run `sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py install-helper`.
- **Update shows `rolled_back` or `failed`**: the reason is in the dashboard history; the full log is in `/var/lib/selfhosted-runner-kit/logs/`. The previous version is already running again after `rolled_back`.
- **`rollback_failed`** or an unreachable panel after an update: run `sudo python3 /opt/selfhosted-runner-kit/scripts/updater.py rollback` (add `--restore-database` if it asks). See [UPDATES.md](UPDATES.md).
- **"Check failed" / rate limit**: GitHub's unauthenticated API limit was hit or the network is down; the next periodic check retries.
