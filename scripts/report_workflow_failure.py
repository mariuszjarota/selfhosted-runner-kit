"""Create or update actionable GitHub issues for failed CI/security workflow runs."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import json
import os
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required", "startup_failure"})
PAGE_SIZE = 100


class ReporterError(RuntimeError):
    """Raised when failure metadata cannot safely be reported."""


def api_request(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    """Call the GitHub REST API and surface permission, transport, and payload errors."""
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api_url}{path}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "selfhosted-runner-kit-failure-reporter",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    try:
        with urlopen(request, timeout=30) as response:
            raw = response.read()
    except HTTPError as exc:
        try:
            error_payload = json.loads(exc.read().decode("utf-8"))
            message = error_payload.get("message", "unknown GitHub API error")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            message = "GitHub API returned an unreadable error response"
        raise ReporterError(f"GitHub API {method} {path} failed ({exc.code}): {message}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ReporterError(f"GitHub API {method} {path} could not be reached: {exc}") from exc
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReporterError(f"GitHub API {method} {path} returned invalid JSON") from exc


def paginated_get(path: str, token: str) -> list[dict[str, Any]]:
    """Read every page and reject malformed API responses rather than losing records."""
    records: list[dict[str, Any]] = []
    expected_count: int | None = None
    page = 1
    while True:
        separator = "&" if "?" in path else "?"
        payload = api_request(
            "GET",
            f"{path}{separator}{urlencode({'per_page': PAGE_SIZE, 'page': page})}",
            token,
        )
        if isinstance(payload, list):
            batch = payload
        elif isinstance(payload, dict):
            batch = payload.get("jobs", payload.get("items"))
        else:
            batch = None
        if not isinstance(batch, list):
            raise ReporterError(f"GitHub API returned malformed paginated data for {path}")
        if any(not isinstance(item, dict) for item in batch):
            raise ReporterError(f"GitHub API returned a malformed record for {path}")
        if isinstance(payload, dict) and "total_count" in payload:
            total = payload["total_count"]
            if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                raise ReporterError(f"GitHub API returned an invalid total_count for {path}")
            if expected_count is None:
                expected_count = total
            elif total != expected_count:
                raise ReporterError(f"GitHub API total_count changed while paging {path}")
        records.extend(batch)
        if len(batch) < PAGE_SIZE:
            if expected_count is not None and len(records) != expected_count:
                raise ReporterError(
                    f"GitHub API returned {len(records)} of {expected_count} records for {path}"
                )
            return records
        page += 1


def safe_text(value: Any, fallback: str = "unknown") -> str:
    """Normalize untrusted event values for safe, readable Markdown/HTML issue content."""
    if value is None:
        return fallback
    text = " ".join(str(value).replace("\x00", "").split())
    return text[:500] if text else fallback


def code(value: Any) -> str:
    """Render untrusted metadata as escaped inline code."""
    normalized = safe_text(value).replace("`", "'")
    return f"`{html.escape(normalized, quote=True)}`"


def timestamp(value: Any) -> str:
    """Normalize event timestamps to UTC while retaining malformed values safely."""
    if not isinstance(value, str) or not value:
        return "unknown"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return safe_text(value)
    if parsed.tzinfo is None:
        return safe_text(value)
    return parsed.astimezone(timezone.utc).isoformat()


def issue_key(workflow_id: Any, job_name: str, branch: str) -> str:
    """Build a stable, opaque deduplication key for one workflow/job/branch tuple."""
    raw = "\0".join((safe_text(workflow_id), job_name, branch)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def failed_jobs(repository: str, run_id: int, token: str) -> list[dict[str, Any]]:
    """Retry briefly for Actions API propagation before using a workflow-level fallback."""
    for attempt in range(3):
        jobs = paginated_get(f"/repos/{repository}/actions/runs/{run_id}/jobs", token)
        failures = [job for job in jobs if job.get("conclusion") in FAILED_CONCLUSIONS]
        if failures or attempt == 2:
            return failures
        time.sleep(1 << attempt)
    return []


def run_url(server_url: str, repository: str, run_id: int) -> str:
    return f"{server_url.rstrip('/')}/{repository}/actions/runs/{run_id}"


def render_run_details(
    run: dict[str, Any],
    job: dict[str, Any],
    repository: str,
    server_url: str,
    run_id: int,
    attempt: int,
) -> str:
    workflow = safe_text(run.get("name"))
    branch = safe_text(run.get("head_branch"))
    job_name = safe_text(job.get("name"))
    job_id = job.get("id")
    url = run_url(server_url, repository, run_id)
    job_url = f"{url}/job/{job_id}" if isinstance(job_id, int) else url
    raw_steps = job.get("steps")
    failed_steps = [
        safe_text(step.get("name"))
        for step in raw_steps
        if isinstance(step, dict) and step.get("conclusion") in FAILED_CONCLUSIONS
    ] if isinstance(raw_steps, list) else []
    steps = ", ".join(code(step) for step in failed_steps) if failed_steps else "Not available"
    return "\n".join(
        [
            f"### {code(workflow)} / {code(job_name)}",
            "",
            f"- **Workflow run:** [#{run_id}]({url}) (attempt {attempt})",
            f"- **Failed job:** [{code(job_name)}]({job_url})",
            f"- **Branch:** {code(branch)}",
            f"- **Event:** {code(run.get('event'))}",
            f"- **Commit:** {code(run.get('head_sha'))}",
            f"- **Actor:** {code((run.get('actor') or {}).get('login') if isinstance(run.get('actor'), dict) else None)}",
            f"- **Failure time (UTC):** {code(timestamp(run.get('updated_at') or run.get('created_at')))}",
            f"- **Failed steps:** {steps}",
            "",
            "Inspect the linked job logs in GitHub Actions. This report intentionally excludes raw log output and artifacts.",
        ]
    )


def report_run(event: dict[str, Any], repository: str, token: str, server_url: str) -> int:
    """Create/update one issue per failed job and branch, idempotently per run attempt."""
    run = event.get("workflow_run")
    if not isinstance(run, dict):
        raise ReporterError("The workflow_run event payload is missing workflow_run metadata")
    if run.get("conclusion") not in FAILED_CONCLUSIONS:
        print(f"Ignoring workflow run with conclusion {safe_text(run.get('conclusion'))}.")
        return 0
    run_id = run.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        raise ReporterError("The failed workflow run has no valid numeric run ID")
    attempt = run.get("run_attempt", 1)
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        attempt = 1
    workflow_id = run.get("workflow_id")
    branch = safe_text(run.get("head_branch"))
    workflow = safe_text(run.get("name"))
    fallback_job_name = "Workflow-level failure (job metadata unavailable)"
    jobs = failed_jobs(repository, run_id, token)
    if not jobs:
        jobs = [{"name": fallback_job_name, "conclusion": "failure"}]

    open_issues = paginated_get(f"/repos/{repository}/issues?state=open", token)
    issue_base = f"/repos/{repository}/issues"
    fallback_marker = (
        f"<!-- selfhosted-runner-kit-failure:"
        f"{issue_key(workflow_id, fallback_job_name, branch)} -->"
    )
    fallback_adopted_marker = "<!-- selfhosted-runner-kit-fallback-adopted -->"
    fallback_run_marker = f"<!-- selfhosted-runner-kit-run:{run_id}:{attempt} -->"
    for job in jobs:
        job_name = safe_text(job.get("name"))
        key = issue_key(workflow_id, job_name, branch)
        marker = f"<!-- selfhosted-runner-kit-failure:{key} -->"
        run_marker = f"<!-- selfhosted-runner-kit-run:{run_id}:{attempt} -->"
        details = render_run_details(run, job, repository, server_url, run_id, attempt)
        title = f"Automated CI failure: {workflow} / {job_name} ({branch})"[:240]
        existing = next(
            (
                issue
                for issue in open_issues
                if "pull_request" not in issue and marker in str(issue.get("body") or "")
            ),
            None,
        )
        if not existing and job_name != fallback_job_name:
            fallback_issue = next(
                (
                    issue
                    for issue in open_issues
                    if "pull_request" not in issue
                    and fallback_marker in str(issue.get("body") or "")
                    and fallback_run_marker in str(issue.get("body") or "")
                    and fallback_adopted_marker not in str(issue.get("body") or "")
                ),
                None,
            )
            if fallback_issue:
                body = str(fallback_issue.get("body") or "")
                updated = (
                    body.rstrip()
                    + "\n\n---\n\n"
                    + fallback_adopted_marker
                    + "\n"
                    + marker
                    + "\n"
                    + run_marker
                    + "\n"
                    + "## Job metadata received"
                    + "\n\n"
                    + details
                    + "\n"
                )
                api_request(
                    "PATCH",
                    f"{issue_base}/{fallback_issue['number']}",
                    token,
                    {"title": title, "body": updated},
                )
                fallback_issue["title"] = title
                fallback_issue["body"] = updated
                print(
                    f"Updated fallback issue #{fallback_issue['number']} with "
                    f"job metadata for {workflow} / {job_name}."
                )
                continue
        if existing:
            body = str(existing.get("body") or "")
            if run_marker in body:
                print(f"Issue #{existing.get('number')} already contains run {run_id} attempt {attempt}.")
                continue
            updated = body.rstrip() + "\n\n---\n\n" + run_marker + "\n" + details + "\n"
            api_request("PATCH", f"{issue_base}/{existing['number']}", token, {"body": updated})
            print(f"Updated issue #{existing['number']} for {workflow} / {job_name}.")
        else:
            body = "\n".join(
                [
                    marker,
                    "## Automated workflow failure",
                    "",
                    "This issue tracks repeated failures for the same workflow, job, and branch. Investigate the linked run, fix the underlying cause, and close this issue only after a successful verification run.",
                    "",
                    run_marker,
                    details,
                    "",
                ]
            )
            created = api_request("POST", issue_base, token, {"title": title, "body": body})
            if not isinstance(created, dict) or not isinstance(created.get("number"), int):
                raise ReporterError("GitHub accepted issue creation but returned no issue number")
            open_issues.append(created)
            print(f"Created issue #{created['number']} for {workflow} / {job_name}.")
    return 0


def main() -> int:
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        print("GITHUB_REPOSITORY is missing or invalid.", file=sys.stderr)
        return 1
    if not token:
        print("GITHUB_TOKEN is required to report workflow failures.", file=sys.stderr)
        return 1
    if not event_path:
        print("GITHUB_EVENT_PATH is required to read workflow_run metadata.", file=sys.stderr)
        return 1
    try:
        with open(event_path, encoding="utf-8") as event_file:
            event = json.load(event_file)
        event_repository = event.get("repository")
        if isinstance(event_repository, dict):
            event_name = event_repository.get("full_name")
            if event_name and event_name.casefold() != repository.casefold():
                raise ReporterError("The workflow event repository does not match GITHUB_REPOSITORY")
        return report_run(event, repository, token, server_url)
    except (OSError, json.JSONDecodeError, ReporterError, KeyError) as exc:
        print(f"Failure issue reporting failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
