"""Publish a rolling count of failed default-branch CI runs as a Shields endpoint."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_URL = (
    "https://api.github.com/repos/mariuszjarota/selfhosted-runner-kit/"
    "actions/workflows/ci.yml/runs"
)
WINDOW = timedelta(days=30)
PAGE_SIZE = 100
MAX_RESULTS = 1000
COUNTED_EVENTS = frozenset({"push", "workflow_dispatch"})


def parse_timestamp(value: str) -> datetime:
    """Parse a GitHub ISO-8601 timestamp and normalize it to UTC."""
    if not isinstance(value, str) or not value:
        raise ValueError("A workflow run is missing its created_at timestamp.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid workflow run timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"Workflow run timestamp has no timezone: {value!r}")
    return parsed.astimezone(timezone.utc)


def count_failures(
    fetch_page: Callable[[int, str], dict[str, Any]],
    now: datetime | None = None,
) -> int:
    """Count failed push/manual runs on main in the exact rolling 30-day window."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = current - WINDOW
    # GitHub's created filter accepts calendar dates; exact timestamps are checked below.
    created_filter = f">={cutoff.date().isoformat()}"
    first = fetch_page(1, created_filter)
    if not isinstance(first, dict):
        raise ValueError("GitHub Actions API returned a non-object response.")
    total = first.get("total_count")
    runs = first.get("workflow_runs")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise ValueError("GitHub Actions API response has an invalid total_count.")
    if not isinstance(runs, list):
        raise ValueError("GitHub Actions API response has no workflow_runs list.")
    if total > MAX_RESULTS:
        raise ValueError(
            f"GitHub reports {total} matching runs; refusing to publish a truncated count."
        )

    failures = 0
    received = 0
    page_count = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    for page in range(1, page_count + 1):
        payload = first if page == 1 else fetch_page(page, created_filter)
        if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
            raise ValueError(f"GitHub Actions API returned malformed data on page {page}.")
        page_runs = payload["workflow_runs"]
        if len(page_runs) > PAGE_SIZE:
            raise ValueError(f"GitHub Actions API returned more than 100 runs on page {page}.")
        received += len(page_runs)
        for run in page_runs:
            if not isinstance(run, dict):
                raise ValueError(f"GitHub Actions API returned a malformed run on page {page}.")
            required = ("head_branch", "event", "conclusion", "created_at")
            if any(key not in run for key in required):
                raise ValueError(f"GitHub Actions run on page {page} is missing required fields.")
            created_at = parse_timestamp(run["created_at"])
            if (
                run["head_branch"] == "main"
                and run["event"] in COUNTED_EVENTS
                and run["conclusion"] == "failure"
                and cutoff <= created_at <= current
            ):
                failures += 1
    if received != total:
        raise ValueError(
            f"GitHub Actions API returned {received} of {total} reported workflow runs."
        )
    return failures


def fetch_page(page: int, created_filter: str) -> dict[str, Any]:
    """Fetch one Actions API page, authenticating when a workflow token is available."""
    query = urlencode(
        {
            "branch": "main",
            "status": "completed",
            "created": created_filter,
            "per_page": PAGE_SIZE,
            "page": page,
        }
    )
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "selfhosted-runner-kit-ci-failure-counter",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"{API_URL}?{query}", headers=headers)
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not retrieve GitHub Actions runs: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("GitHub Actions API returned a non-object response.")
    return payload


def endpoint_document(
    failures: int | None,
    updated_at: datetime,
) -> dict[str, Any]:
    """Build a Shields endpoint document; None explicitly represents unavailable data."""
    if failures is None:
        message, color = "unavailable", "lightgrey"
    elif failures == 0:
        message, color = "0", "brightgreen"
    elif failures > 0:
        message, color = str(failures), "red"
    else:
        raise ValueError("Failure count cannot be negative.")
    return {
        "schemaVersion": 1,
        "label": "CI failures (main, 30d)",
        "message": message,
        "color": color,
        "namedLogo": "githubactions",
        "cacheSeconds": 300,
        "updated_at": updated_at.astimezone(timezone.utc).isoformat(),
    }


def write_document(path: Path, document: dict[str, Any]) -> None:
    """Atomically replace the endpoint document to prevent partial publication."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            temporary_name = temporary.name
            json.dump(document, temporary, ensure_ascii=False, indent=2)
            temporary.write("\\n")
        os.replace(temporary_name, path)
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        failures = count_failures(fetch_page, now)
        document = endpoint_document(failures, now)
    except (RuntimeError, ValueError) as exc:
        write_document(args.output, endpoint_document(None, now))
        print(str(exc), file=sys.stderr)
        return 1
    write_document(args.output, document)
    print(f"Published {failures} failed CI run(s) from the last 30 days.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
