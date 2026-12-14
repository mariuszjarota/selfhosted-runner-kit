# Automatic CI and security failure issues

The `Automated failure issue` workflow reports completed failures from the repository's
`CI`, `Security` and `Release` workflows. Reporting is enabled by default; no repository variable
or secret other than the automatically provided `GITHUB_TOKEN` is required.

## Coverage and maintenance

The `workflow_run` trigger uses an explicit workflow-name allowlist:

- `CI` — Python tests/lint, shell checks, and Compose validation.
- `Security` — Trivy, ClamAV, dependency malware analysis, and dependency vulnerability checks.
- `Release` — tag-triggered verification and publication of the update artifact (see [UPDATES.md](UPDATES.md)).

When adding, renaming, or replacing a CI/security workflow, update the `workflows` list
in `.github/workflows/issue-on-failure.yml` in the same change. GitHub's `workflow_run`
trigger matches workflow names, not arbitrary future workflows; this allowlist is the
intentional, reviewable coverage boundary. Operational publisher/watchdog workflows are
not CI/security gates and are not included.

Upstream runs with conclusion `failure`, `timed_out`, `action_required`, or
`startup_failure` are reported. Successful, cancelled, skipped, neutral, and stale
runs do not create issues. Pull-request runs targeting `main`,
including runs originating from forks, are eligible when their CI/security workflow
completes with a failure.

## Issue contents and deduplication

The reporter retrieves job metadata through the Actions API and creates or updates one
open issue for each workflow/job/branch tuple. If the completed run is visible before its
job list has propagated, the reporter retries the job lookup three times with a short
backoff before creating a workflow-level fallback issue. If the same run attempt is
delivered again after job metadata becomes available, that fallback issue is enriched
in place with the job-specific marker, title, and details instead of creating a duplicate.
Each report includes the workflow and job,
branch, event, commit SHA, actor, failure timestamp, run/attempt URL, job URL, and failed
step names when GitHub provides them. If GitHub reports a failed workflow but no failed
job metadata, a workflow-level fallback issue is created with the run link.

Subsequent failures for the same tuple append a new run section to the existing issue.
A stable hidden marker identifies the tuple; a second marker makes delivery of the same
run attempt idempotent. Closing an issue ends that deduplication period, so a later failure
creates a fresh issue. Repeated delivery of the same upstream run is serialized by its
run ID and remains idempotent. Separate upstream runs are processed independently so a
burst of failures cannot replace an earlier pending reporter run.

Raw logs, artifacts, secrets, and token values are never copied into issue bodies. The
reporter links directly to the failed job so maintainers can inspect logs in GitHub with
their normal permissions. Event-derived values are treated as untrusted text and are not
interpolated into shell commands.

## Permissions and fork safety

The reporting job requests only:

- `actions: read` to identify failed jobs and steps;
- `contents: read` to check out the trusted default-branch reporter code;
- `issues: write` to create or update tracking issues.

The workflow checks out only the trusted default branch, with checkout credentials
persistence disabled. It does not check out the failed run's head SHA, execute pull
request code, download artifacts, or publish log excerpts. This is important because
`workflow_run` runs in the base repository's privileged context, including when the
upstream pull request comes from a fork.

If repository or organization Actions policy restricts `GITHUB_TOKEN` permissions,
allow the workflow's explicit `actions: read`, `contents: read`, and `issues: write`
permissions. An API, permission, malformed-response, or network error fails the reporter
job and is visible in its logs; the original CI/security run remains failed independently.

## Manual verification

1. Run a controlled failing job in `CI` on a test branch, or in `Security` through a pull request targeting `main` (or a manual dispatch from a test ref).
2. Confirm `Automated failure issue` starts after the upstream run completes and the
   `report` job succeeds.
3. Confirm one issue exists with the failed job, branch, event, SHA, actor, timestamp,
   run link, job link, and failed step names.
4. Repeat the same run attempt delivery (or rerun the reporter) and confirm no duplicate
   section is appended.
5. Trigger another failure for the same workflow/job/branch and confirm the existing
   open issue receives a second run section.
6. Confirm a successful, cancelled, or skipped upstream run does not create or update
   an issue.
7. Temporarily remove `issues: write` only in a test repository and confirm the reporter
   job fails visibly with the GitHub API permission error rather than succeeding silently.

The repository unit tests exercise the reporter's filtering, job discovery, fallback,
deduplication, idempotency, delayed-metadata retries and fallback reconciliation, pagination,
untrusted metadata handling, and API error paths.
