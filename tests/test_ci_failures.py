"""Tests for the public CI failure-count endpoint generator."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from scripts.ci_failures import (
    PAGE_SIZE,
    count_failures,
    endpoint_document,
    fetch_page,
    main,
    write_document,
)


NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def run(
    *,
    branch="main",
    event="push",
    conclusion="failure",
    created_at=None,
):
    return {
        "head_branch": branch,
        "event": event,
        "conclusion": conclusion,
        "created_at": (created_at or NOW).isoformat(),
    }


class CIFailureCountTests(unittest.TestCase):
    def test_counts_only_failed_main_pushes_and_manual_runs_in_window(self):
        runs = [
            run(),
            run(event="workflow_dispatch"),
            run(branch="feature/example"),
            run(event="pull_request"),
            run(conclusion="success"),
            run(conclusion="cancelled"),
            run(created_at=NOW - timedelta(days=30, seconds=1)),
            run(created_at=NOW - timedelta(days=30)),
            run(created_at=NOW + timedelta(seconds=1)),
        ]

        def fetch_page(page, _created):
            self.assertEqual(page, 1)
            return {"total_count": len(runs), "workflow_runs": runs}

        self.assertEqual(count_failures(fetch_page, NOW), 3)

    def test_counts_across_all_pages(self):
        first_page = [run() for _ in range(PAGE_SIZE)]
        second_page = [run(conclusion="success") for _ in range(3)]
        calls = []

        def fetch_page(page, _created):
            calls.append(page)
            return {
                "total_count": 103,
                "workflow_runs": first_page if page == 1 else second_page,
            }

        self.assertEqual(count_failures(fetch_page, NOW), PAGE_SIZE)
        self.assertEqual(calls, [1, 2])

    def test_rejects_incomplete_pagination_instead_of_underreporting(self):
        def fetch_page(page, _created):
            return {
                "total_count": 101,
                "workflow_runs": [run()] if page == 1 else [],
            }

        with self.assertRaisesRegex(ValueError, "returned 1 of 101"):
            count_failures(fetch_page, NOW)

    def test_refuses_to_publish_a_truncated_result_over_api_limit(self):
        def fetch_page(_page, _created):
            return {"total_count": 1001, "workflow_runs": []}

        with self.assertRaisesRegex(ValueError, "truncated count"):
            count_failures(fetch_page, NOW)

    def test_rejects_malformed_api_payload(self):
        with self.assertRaisesRegex(ValueError, "total_count"):
            count_failures(lambda _page, _created: {"workflow_runs": []}, NOW)

        with self.assertRaisesRegex(ValueError, "missing required fields"):
            count_failures(
                lambda _page, _created: {
                    "total_count": 1,
                    "workflow_runs": [{"head_branch": "main"}],
                },
                NOW,
            )

    def test_propagates_api_errors_instead_of_reporting_zero(self):
        def fetch_page(_page, _created):
            raise RuntimeError("rate limit exceeded")

        with self.assertRaisesRegex(RuntimeError, "rate limit"):
            count_failures(fetch_page, NOW)

    def test_api_request_uses_github_token_when_available(self):
        response = BytesIO(b'{"total_count": 0, "workflow_runs": []}')
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": "test-token"}),
            patch("scripts.ci_failures.urlopen", return_value=response) as mocked_urlopen,
        ):
            self.assertEqual(fetch_page(2, ">=2026-11-14"), {
                "total_count": 0,
                "workflow_runs": [],
            })

        request = mocked_urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertIn("page=2", request.full_url)
        self.assertIn("branch=main", request.full_url)

    def test_api_request_remains_compatible_without_a_token(self):
        response = BytesIO(b'{"total_count": 0, "workflow_runs": []}')
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("scripts.ci_failures.urlopen", return_value=response) as mocked_urlopen,
        ):
            fetch_page(1, ">=2026-11-14")

        request = mocked_urlopen.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))

    def test_http_403_rate_limit_is_reported_as_an_api_error(self):
        error = HTTPError(
            "https://api.github.com",
            403,
            "rate limit exceeded",
            {},
            BytesIO(b'{"message":"API rate limit exceeded"}'),
        )
        with patch("scripts.ci_failures.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "HTTP Error 403: rate limit exceeded"):
                fetch_page(1, ">=2026-11-14")

    def test_zero_and_nonzero_badges_are_explicit(self):
        zero = endpoint_document(0, NOW)
        failed = endpoint_document(3, NOW)
        unavailable = endpoint_document(None, NOW)

        self.assertEqual((zero["message"], zero["color"]), ("0", "brightgreen"))
        self.assertEqual((failed["message"], failed["color"]), ("3", "red"))
        self.assertEqual(
            (unavailable["message"], unavailable["color"]),
            ("unavailable", "lightgrey"),
        )
        self.assertEqual(zero["cacheSeconds"], 300)

    def test_cli_publishes_unavailable_document_when_api_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "ci-failures.json"
            with (
                patch("sys.argv", ["ci_failures.py", "--output", str(output)]),
                patch("scripts.ci_failures.fetch_page", side_effect=RuntimeError("API down")),
            ):
                self.assertEqual(main(), 1)
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(document["message"], "unavailable")
            self.assertIn("updated_at", document)

    def test_rejects_negative_counts(self):
        with self.assertRaisesRegex(ValueError, "cannot be negative"):
            endpoint_document(-1, NOW)

    def test_writes_json_atomically_as_a_complete_document(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "ci-failures.json"
            document = endpoint_document(2, NOW)
            write_document(output, document)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), document)
            self.assertEqual(list(output.parent.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
