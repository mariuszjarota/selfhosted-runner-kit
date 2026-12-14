"""Regression tests for automatic CI/security failure issue reporting."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from scripts.report_workflow_failure import (
    ReporterError,
    failed_jobs,
    issue_key,
    paginated_get,
    report_run,
)


REPOSITORY = "mariuszjarota/selfhosted-runner-kit"
TOKEN = "test-token"
SERVER = "https://github.com"


def event(*, conclusion="failure", branch="main", run_id=123, attempt=1):
    return {
        "workflow_run": {
            "id": run_id,
            "workflow_id": 456,
            "name": "Security",
            "conclusion": conclusion,
            "head_branch": branch,
            "head_sha": "abc123",
            "event": "push",
            "run_attempt": attempt,
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:03:00Z",
            "actor": {"login": "contributor"},
        }
    }


def failed_job(job_id=789, name="python-dependencies"):
    return {
        "id": job_id,
        "name": name,
        "conclusion": "failure",
        "steps": [
            {"name": "Install", "conclusion": "success"},
            {"name": "GuardDog scan", "conclusion": "failure"},
        ],
    }


class FailureReporterTests(unittest.TestCase):
    def test_ignores_success_cancelled_and_skipped_runs_without_api_calls(self):
        for conclusion in ("success", "cancelled", "skipped", "neutral", "stale"):
            with self.subTest(conclusion=conclusion), patch(
                "scripts.report_workflow_failure.api_request"
            ) as request:
                self.assertEqual(report_run(event(conclusion=conclusion), REPOSITORY, TOKEN, SERVER), 0)
                request.assert_not_called()

    def test_reports_timed_out_workflow_runs(self):
        timed_out = event()
        timed_out["workflow_run"]["conclusion"] = "timed_out"
        job = failed_job()
        job["conclusion"] = "timed_out"
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [], {"number": 43}],
        ) as request:
            report_run(timed_out, REPOSITORY, TOKEN, SERVER)
        self.assertEqual(request.call_args_list[-1].args[0], "POST")

    def test_creates_actionable_issue_for_each_failed_job(self):
        job = failed_job()
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [], {"number": 42}],
        ) as request:
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        create = request.call_args_list[-1]
        self.assertEqual(create.args[0], "POST")
        self.assertEqual(create.args[1], f"/repos/{REPOSITORY}/issues")
        payload = create.args[3]
        self.assertIn("Security", payload["title"])
        self.assertIn("python-dependencies", payload["title"])
        self.assertIn("GuardDog scan", payload["body"])
        self.assertIn("/actions/runs/123/job/789", payload["body"])
        self.assertIn("abc123", payload["body"])
        self.assertNotIn("SECRET_VALUE", payload["body"])

    def test_updates_existing_open_issue_and_appends_new_run(self):
        job = failed_job()
        marker = f"<!-- selfhosted-runner-kit-failure:{issue_key(456, job['name'], 'main')} -->"
        existing = {"number": 7, "body": marker + "\nEarlier failure"}
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [existing], {}],
        ) as request:
            report_run(event(run_id=124), REPOSITORY, TOKEN, SERVER)
        update = request.call_args_list[-1]
        self.assertEqual(update.args[0], "PATCH")
        self.assertEqual(update.args[1], f"/repos/{REPOSITORY}/issues/7")
        self.assertIn("Earlier failure", update.args[3]["body"])
        self.assertIn("run:124:1", update.args[3]["body"])

    def test_duplicate_delivery_is_idempotent(self):
        job = failed_job()
        marker = f"<!-- selfhosted-runner-kit-failure:{issue_key(456, job['name'], 'main')} -->"
        existing = {"number": 7, "body": marker + "\n<!-- selfhosted-runner-kit-run:123:1 -->"}
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [existing]],
        ) as request:
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        self.assertEqual(request.call_count, 2)

    def test_deduplicates_by_workflow_job_and_branch(self):
        self.assertEqual(issue_key(1, "test", "main"), issue_key(1, "test", "main"))
        self.assertNotEqual(issue_key(1, "test", "main"), issue_key(1, "test", "feature"))
        self.assertNotEqual(issue_key(1, "test", "main"), issue_key(2, "test", "main"))
        self.assertNotEqual(issue_key(1, "test", "main"), issue_key(1, "other", "main"))

    def test_uses_workflow_level_fallback_when_jobs_list_stays_empty(self):
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": []}, {"jobs": []}, {"jobs": []}, [], {"number": 10}],
        ) as request, patch("scripts.report_workflow_failure.time.sleep"):
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        body = request.call_args_list[-1].args[3]["body"]
        self.assertIn("job metadata unavailable", body)
        self.assertIn("/actions/runs/123", body)
        self.assertEqual(request.call_count, 5)

    def test_retries_when_job_metadata_is_temporarily_empty(self):
        job = failed_job()
        with patch(
            "scripts.report_workflow_failure.paginated_get",
            side_effect=[[], [job], []],
        ) as get_page, patch(
            "scripts.report_workflow_failure.api_request",
            return_value={"number": 44},
        ) as request, patch("scripts.report_workflow_failure.time.sleep") as sleep:
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        self.assertEqual(get_page.call_count, 3)
        sleep.assert_called_once_with(1)
        self.assertEqual(request.call_args.args[0], "POST")
        self.assertIn("python-dependencies", request.call_args.args[3]["title"])

    def test_enriches_existing_fallback_issue_when_same_run_job_metadata_arrives(self):
        fallback_name = "Workflow-level failure (job metadata unavailable)"
        fallback_key = issue_key(456, fallback_name, "main")
        fallback_marker = f"<!-- selfhosted-runner-kit-failure:{fallback_key} -->"
        run_marker = "<!-- selfhosted-runner-kit-run:123:1 -->"
        fallback = {
            "number": 45,
            "title": "Automated CI failure: Security / Workflow-level failure",
            "body": "\\n".join([fallback_marker, run_marker, "Original fallback report"]),
        }
        with patch(
            "scripts.report_workflow_failure.paginated_get",
            side_effect=[[failed_job()], [fallback]],
        ), patch("scripts.report_workflow_failure.api_request", return_value={}) as request:
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        self.assertEqual(request.call_args.args[0], "PATCH")
        self.assertEqual(request.call_args.args[1], f"/repos/{REPOSITORY}/issues/45")
        payload = request.call_args.args[3]
        self.assertIn("python-dependencies", payload["title"])
        self.assertIn(fallback_marker, payload["body"])
        self.assertIn("fallback-adopted", payload["body"])
        self.assertIn("selfhosted-runner-kit-failure:", payload["body"])
        self.assertIn("Job metadata received", payload["body"])
        self.assertIn("Original fallback report", payload["body"])

    def test_does_not_create_issue_when_jobs_api_permission_fails(self):
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=ReporterError("403: Resource not accessible by integration"),
        ) as request:
            with self.assertRaisesRegex(ReporterError, "403"):
                report_run(event(), REPOSITORY, TOKEN, SERVER)
        request.assert_called_once()

    def test_issue_creation_permission_failure_is_propagated(self):
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [failed_job()]}, [], ReporterError("403: Issues write denied")],
        ):
            with self.assertRaisesRegex(ReporterError, "Issues write denied"):
                report_run(event(), REPOSITORY, TOKEN, SERVER)

    def test_rejects_malformed_jobs_payload(self):
        with patch("scripts.report_workflow_failure.api_request", return_value={"jobs": "bad"}):
            with self.assertRaisesRegex(ReporterError, "malformed paginated"):
                failed_jobs(REPOSITORY, 123, TOKEN)

    def test_paginates_jobs_and_issue_lists(self):
        full = [{"id": index} for index in range(100)]
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": full}, {"jobs": [{"id": 101}]}, full, []],
        ) as request:
            self.assertEqual(len(paginated_get("/jobs", TOKEN)), 101)
            self.assertEqual(len(paginated_get("/issues", TOKEN)), 100)
        self.assertEqual(request.call_count, 4)

    def test_handles_missing_step_metadata_without_losing_the_failure_issue(self):
        job = failed_job()
        job["steps"] = None
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [], {"number": 12}],
        ) as request:
            report_run(event(), REPOSITORY, TOKEN, SERVER)
        self.assertIn("Failed steps:** Not available", request.call_args_list[-1].args[3]["body"])

    def test_rejects_incomplete_api_pagination(self):
        with patch(
            "scripts.report_workflow_failure.api_request",
            return_value={"total_count": 101, "jobs": [{"id": 1}]},
        ):
            with self.assertRaisesRegex(ReporterError, "returned 1 of 101"):
                paginated_get("/jobs", TOKEN)

    def test_untrusted_job_and_branch_metadata_is_not_interpreted_as_markdown(self):
        job = failed_job(name="`[evil](https://example.invalid)`")
        malicious_event = event(branch="feature/<script>alert(1)</script>")
        with patch(
            "scripts.report_workflow_failure.api_request",
            side_effect=[{"jobs": [job]}, [], {"number": 11}],
        ) as request:
            report_run(malicious_event, REPOSITORY, TOKEN, SERVER)
        payload = request.call_args_list[-1].args[3]
        self.assertNotIn("<script>", payload["body"])
        self.assertIn("&lt;script&gt;", payload["body"])


if __name__ == "__main__":
    unittest.main()
