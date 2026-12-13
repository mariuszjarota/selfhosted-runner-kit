# Notifications and TTL

## TTL behavior

TTL is a maximum lifetime measured from runner creation, not an idle-time detector. Set a positive number of hours in the Add runner form. MAX_TTL_HOURS controls the maximum. A value of 0 creates a runner with no automatic expiry. Extend 24h moves expiry forward. The background scheduler checks at SCHEDULER_INTERVAL_SECONDS and removes expired containers.

The scheduler decrypts the runner's stored PAT in memory, attempts to unregister the matching GitHub runner through the GitHub API, then removes the container and its workspace. If the PAT has been revoked or permissions changed, API unregistration may fail; the container is still removed and the stale GitHub registration must be removed manually in GitHub Settings → Actions → Runners.

## SMTP

Set these variables in /opt/selfhosted-runner-kit/.env:

~~~dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=runner-kit@example.com
SMTP_PASSWORD=APP_SPECIFIC_PASSWORD
SMTP_STARTTLS=true
SMTP_FROM=runner-kit@example.com
SMTP_TO=admin@example.com
~~~

For Gmail use smtp.gmail.com, port 587, STARTTLS and an app password where account policy permits it. The application currently supports SMTP with optional STARTTLS, not implicit SMTPS. Restart the panel after editing .env and use Send test email.

Events include runner creation, expiry warning, TTL removal and repeated health failures. Host-level RAM/disk threshold alerts are not implemented in this release; use a host monitoring agent for those signals.

## Optional automated GitHub Issues

Set GITHUB_ISSUES_ENABLED=true, GITHUB_ISSUES_REPOSITORY=owner/repository and GITHUB_ISSUES_TOKEN to a token with Issues read/write access. Runtime issue reporting deduplicates identical fingerprints for 24 hours.


## Host resource alerts

The scheduler reads host memory information from /proc/meminfo and disk usage for the persistent data filesystem. It sends an email on threshold crossing and another when the resource recovers. Configure HOST_MEMORY_WARNING_PERCENT and HOST_DISK_WARNING_PERCENT (defaults: 90). Runtime issue reporting is also attempted when enabled. Containerized /proc visibility and filesystem mounts depend on the host's Docker configuration; validate the reported values on your VPS.
