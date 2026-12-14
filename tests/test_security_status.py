# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import json
from datetime import datetime, timedelta, timezone

from scripts.security_status import (
    badge_document,
    clamav_report,
    guarddog_report,
    main,
    pip_audit_report,
    refresh_badge_document,
)


def test_clamav_clean_scan_is_passed():
    report = clamav_report("Scanned files: 42\nInfected files: 0\n", 0, "source tree", "ClamAV 1.4")
    assert report["status"] == "passed"
    assert report["finding_count"] == 0
    assert report["scanned_file_count"] == 42
    assert report["completed_at"].endswith("Z")
    assert report["signature_version"] is None


def test_clamav_detection_is_findings_not_execution_failure():
    report = clamav_report("Scanned files: 42\nInfected files: 2\n", 1, "source tree", "ClamAV 1.4")
    assert report["status"] == "findings"
    assert report["finding_count"] == 2


def test_clamav_database_update_failure_is_failed_without_completion():
    report = clamav_report("", 2, "source tree", "ClamAV 1.4", "freshclam failed")
    assert report["status"] == "failed"
    assert report["completed_at"] is None
    assert "freshclam failed" in report["error"]


def test_clamav_missing_summary_zero_scanned_files_and_inconsistent_exit_are_failed():
    assert clamav_report("scan interrupted", 0, "source", "1")["status"] == "failed"
    assert clamav_report("Infected files: 0", 0, "source", "1")["status"] == "failed"
    assert clamav_report("Scanned files: 0\nInfected files: 0", 0, "source", "1")["status"] == "failed"
    assert clamav_report("Scanned files: 42\nInfected files: 0", 1, "source", "1")["status"] == "failed"


def test_guarddog_uses_package_risk_scores_not_raw_capability_matches():
    packages = [
        {
            "dependency": "ordinary-library",
            "version": "1.0",
            "result": {
                "issues": 77,
                "errors": {},
                "risk_score": {"label": "no_risks_detected", "score": 0.0},
                "risks": [],
            },
        },
        {
            "dependency": "low-risk-library",
            "version": "2.0",
            "result": {
                "issues": 2,
                "errors": {},
                "risk_score": {"label": "low", "score": 4.9},
                "risks": [{"name": "risk.filesystem"}],
            },
        },
        {
            "dependency": "suspicious-library",
            "version": "3.0",
            "result": {
                "issues": 4,
                "errors": {},
                "risk_score": {"label": "suspicious", "score": 5.8},
                "risks": [{"name": "risk.network"}],
            },
        },
        {
            "dependency": "high-risk-library",
            "version": "4.0",
            "result": {
                "issues": 2,
                "errors": {},
                "risk_score": {"label": "high_risk", "score": 7.4},
                "risks": [{"name": "risk.credential_theft"}],
            },
        },
    ]
    report = guarddog_report(json.dumps(packages), 0, "resolved dependencies", "3.2.0")
    assert report["status"] == "findings"
    assert report["package_count"] == 4
    assert report["raw_issue_count"] == 85
    assert report["risk_count"] == 3
    assert report["low_risk_count"] == 1
    assert report["finding_count"] == 2


def test_guarddog_low_risk_is_non_blocking_but_reported():
    packages = [{
        "dependency": "low-risk-library",
        "version": "1.0",
        "result": {
            "issues": 1,
            "errors": {},
            "risk_score": {"label": "low", "score": 4.0},
            "risks": [{"name": "risk.runtime"}],
        },
    }]
    report = guarddog_report(json.dumps(packages), 0, "dependencies", "3.2.0")
    assert report["status"] == "low_risk"
    assert report["finding_count"] == 0
    assert report["low_risk_count"] == 1


def test_guarddog_rule_execution_errors_and_inconsistent_scores_fail_closed():
    packages = [{
        "dependency": "example",
        "version": "1.0",
        "result": {
            "issues": 0,
            "errors": {"rule": "failed to execute"},
            "risk_score": {"label": "no_risks_detected", "score": 0.0},
            "risks": [],
        },
    }]
    assert guarddog_report(json.dumps(packages), 0, "dependencies", "3.2.0")["status"] == "failed"
    packages[0]["result"]["errors"] = {}
    packages[0]["result"]["risk_score"] = {"label": "high_risk", "score": 2.0}
    assert guarddog_report(json.dumps(packages), 0, "dependencies", "3.2.0")["status"] == "failed"


def test_guarddog_missing_or_invalid_report_is_failed():
    assert guarddog_report("", 0, "dependencies", "3.2.0")["status"] == "failed"
    assert guarddog_report("[]", 0, "dependencies", "3.2.0")["status"] == "failed"
    assert guarddog_report("not json", 0, "dependencies", "3.2.0")["status"] == "failed"
    assert guarddog_report("[]", 2, "dependencies", "3.2.0")["status"] == "failed"


def test_pip_audit_clean_and_vulnerable_results():
    clean = json.dumps({"dependencies": [{"name": "example", "version": "1.0", "vulns": []}]})
    vulnerable = json.dumps({
        "dependencies": [
            {"name": "example", "version": "1.0", "vulns": [{"id": "GHSA-test"}]},
            {"name": "Example", "version": "1.0", "vulns": [{"id": "GHSA-test"}]},
        ]
    })
    assert pip_audit_report(clean, 0, "runtime and development", "2.10.1")["status"] == "passed"
    report = pip_audit_report(vulnerable, 1, "runtime and development", "2.10.1")
    assert report["status"] == "findings"
    assert report["finding_count"] == 1


def test_pip_audit_deduplicates_repeated_advisory_records():
    document = json.dumps({
        "dependencies": [{
            "name": "requests",
            "version": "2.32.3",
            "vulns": [
                {"id": "PYSEC-2026-1872"},
                {"id": "PYSEC-2026-1872"},
                {"id": "PYSEC-2026-2275"},
            ],
        }]
    })
    report = pip_audit_report(document, 1, "dependencies", "2.10.1")
    assert report["status"] == "findings"
    assert report["finding_count"] == 2


def test_pip_audit_invalid_or_inconsistent_result_is_failed():
    assert pip_audit_report("{}", 0, "dependencies", "2.10.1")["status"] == "failed"
    assert pip_audit_report('{"dependencies":[]}', 0, "dependencies", "2.10.1")["status"] == "failed"
    assert pip_audit_report('{"dependencies":[]}', 1, "dependencies", "2.10.1")["status"] == "failed"
    assert pip_audit_report("not json", 0, "dependencies", "2.10.1")["status"] == "failed"
    assert pip_audit_report('{"dependencies":[]}', 2, "dependencies", "2.10.1")["status"] == "failed"


def test_badge_is_unknown_when_report_is_missing_or_stale(tmp_path):
    missing = tmp_path / "missing.json"
    output = tmp_path / "badge.json"
    badge = badge_document(missing, "ClamAV", output)
    assert badge["color"] == "lightgrey"
    assert badge["message"] == "report unavailable"

    old = datetime.now(timezone.utc) - timedelta(days=9)
    timestamp = old.isoformat().replace("+00:00", "Z")
    report = {
        "schema_version": 1,
        "scanner": "clamav",
        "scope": "source tree",
        "tool_version": "ClamAV 1.4",
        "status": "passed",
        "checked_at": timestamp,
        "completed_at": timestamp,
        "finding_count": 0,
        "scanned_file_count": 42,
    }
    missing.write_text(json.dumps(report), encoding="utf-8")
    badge = badge_document(missing, "ClamAV", output)
    assert badge["message"].startswith("stale · ")
    assert badge["color"] == "lightgrey"


def test_badge_colors_findings_and_failed_without_greenwashing(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    checked_at = datetime.now(timezone.utc).isoformat()
    base = {
        "schema_version": 1,
        "scanner": "guarddog",
        "scope": "resolved dependencies",
        "tool_version": "GuardDog 3.2.0",
        "checked_at": checked_at,
        "completed_at": checked_at,
        "finding_count": 3,
    }
    report_path.write_text(json.dumps({**base, "status": "findings"}), encoding="utf-8")
    badge = badge_document(report_path, "GuardDog", output)
    assert badge["color"] == "orange"
    assert "3 suspicious package(s)" in badge["message"]

    report_path.write_text(
        json.dumps({**base, "status": "failed", "finding_count": None, "completed_at": None}),
        encoding="utf-8",
    )
    badge = badge_document(report_path, "GuardDog", output)
    assert badge["color"] == "red"
    assert badge["message"].startswith("failed")


def test_badge_rejects_future_or_timezone_naive_timestamps(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    for timestamp in (
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "2026-12-13T10:00:00",
    ):
        report_path.write_text(
            json.dumps({
                "schema_version": 1,
                "scanner": "clamav",
                "scope": "source tree",
                "tool_version": "ClamAV 1.4",
                "status": "passed",
                "checked_at": timestamp,
                "completed_at": timestamp,
                "finding_count": 0,
            }),
            encoding="utf-8",
        )
        badge = badge_document(report_path, "ClamAV", output)
        assert badge["color"] == "lightgrey"
        assert badge["message"] == "report unavailable"



def test_badge_never_marks_incomplete_clean_report_as_green(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    report_path.write_text(json.dumps({
        "schema_version": 1,
        "scanner": "clamav",
        "scope": "source tree",
        "tool_version": "ClamAV 1.4",
        "status": "passed",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }), encoding="utf-8")
    badge = badge_document(report_path, "ClamAV", output)
    assert badge["color"] == "lightgrey"
    assert badge["message"] == "report unavailable"

    report_path.write_text(json.dumps({
        "schema_version": 1,
        "scanner": "clamav",
        "scope": "source tree",
        "tool_version": "ClamAV 1.4",
        "status": "passed",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "finding_count": 0,
        "scanned_file_count": 0,
    }), encoding="utf-8")
    badge = badge_document(report_path, "ClamAV", output)
    assert badge["color"] == "lightgrey"
    assert badge["message"] == "report unavailable"



def test_badge_marks_a_valid_zero_finding_report_green(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    report = clamav_report("Scanned files: 42\nInfected files: 0", 0, "source tree", "ClamAV 1.4")
    report_path.write_text(json.dumps(report), encoding="utf-8")
    badge = badge_document(report_path, "ClamAV", output)
    assert badge["color"] == "brightgreen"
    assert badge["message"].startswith("clean · ")



def test_clamav_report_extracts_signature_database_version():
    report = clamav_report(
        "Scanned files: 42\nInfected files: 0",
        0,
        "source tree",
        "ClamAV 1.4.3/28000/Mon Dec 14 00:00:00 2026",
    )
    assert report["signature_version"] == "28000/Mon Dec 14 00:00:00 2026"



def test_daily_refresh_expires_old_green_badges(tmp_path):
    badge_path = tmp_path / "clamav.json"
    old = datetime.now(timezone.utc) - timedelta(days=9)
    badge_path.write_text(json.dumps({
        "schemaVersion": 1,
        "label": "ClamAV",
        "message": "clean · old",
        "color": "brightgreen",
        "status": "passed",
        "checked_at": old.isoformat().replace("+00:00", "Z"),
    }), encoding="utf-8")

    refreshed = refresh_badge_document(badge_path, badge_path, "ClamAV")
    assert refreshed["status"] == "unknown"
    assert refreshed["message"].startswith("stale · ")
    assert refreshed["color"] == "lightgrey"


def test_daily_refresh_preserves_recent_findings_and_failures(tmp_path):
    badge_path = tmp_path / "status.json"
    recent = datetime.now(timezone.utc).isoformat()
    for status, message, color in (
        ("findings", "2 finding(s) · recent", "orange"),
        ("failed", "failed · recent", "red"),
    ):
        badge_path.write_text(json.dumps({
            "schemaVersion": 1,
            "label": "Dependency scan",
            "message": message,
            "color": color,
            "status": status,
            "checked_at": recent,
        }), encoding="utf-8")
        refreshed = refresh_badge_document(badge_path, badge_path, "Dependency scan")
        assert refreshed["status"] == status
        assert refreshed["message"] == message
        assert refreshed["color"] == color


def test_daily_refresh_rejects_missing_or_future_timestamps(tmp_path):
    badge_path = tmp_path / "status.json"
    for timestamp in (
        None,
        (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    ):
        badge_path.write_text(json.dumps({
            "schemaVersion": 1,
            "label": "ClamAV",
            "message": "clean · recent",
            "color": "brightgreen",
            "status": "passed",
            "checked_at": timestamp,
        }), encoding="utf-8")
        refreshed = refresh_badge_document(badge_path, badge_path, "ClamAV")
        assert refreshed["status"] == "unknown"
        assert refreshed["color"] == "lightgrey"



def test_daily_refresh_preserves_already_unknown_stale_badges(tmp_path):
    badge_path = tmp_path / "status.json"
    old = datetime.now(timezone.utc) - timedelta(days=10)
    badge_path.write_text(json.dumps({
        "schemaVersion": 1,
        "label": "ClamAV",
        "message": f"stale · {old.strftime('%Y-%m-%d %H:%M UTC')}",
        "color": "lightgrey",
        "status": "unknown",
        "checked_at": old.isoformat().replace("+00:00", "Z"),
    }), encoding="utf-8")
    refreshed = refresh_badge_document(badge_path, badge_path, "ClamAV")
    assert refreshed["status"] == "unknown"
    assert refreshed["message"].startswith("stale · ")
    assert refreshed["checked_at"] is not None



def test_guarddog_low_risk_badge_is_yellow_and_non_blocking(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    report = guarddog_report(json.dumps([{
        "dependency": "ordinary-library",
        "version": "1.0",
        "result": {
            "issues": 1,
            "errors": {},
            "risk_score": {"label": "low", "score": 4.2},
            "risks": [{"name": "risk.runtime"}],
        },
    }]), 0, "dependencies", "3.2.0")
    report_path.write_text(json.dumps(report), encoding="utf-8")
    badge = badge_document(report_path, "Dependency malware", output)
    assert badge["status"] == "low_risk"
    assert badge["color"] == "yellow"
    assert "1 low-risk package(s)" in badge["message"]



def test_daily_refresh_preserves_recent_low_risk_badges(tmp_path):
    badge_path = tmp_path / "status.json"
    recent = datetime.now(timezone.utc).isoformat()
    badge_path.write_text(json.dumps({
        "schemaVersion": 1,
        "label": "Dependency malware",
        "message": "1 low-risk package(s) · recent",
        "color": "yellow",
        "status": "low_risk",
        "checked_at": recent,
    }), encoding="utf-8")
    refreshed = refresh_badge_document(badge_path, badge_path, "Dependency malware")
    assert refreshed["status"] == "low_risk"
    assert refreshed["color"] == "yellow"



def test_guarddog_allows_only_exact_reviewed_package_versions_and_rules():
    packages = [
        {
            "dependency": "Pygments",
            "version": "2.21.0",
            "result": {
                "issues": 2,
                "errors": {},
                "risk_score": {"label": "suspicious", "score": 6.9},
                "risks": [
                    {"threat_rule": "threat-network-exfiltration"},
                    {"threat_rule": "threat-runtime-obfuscation-unicode"},
                ],
            },
        },
        {
            "dependency": "ruff",
            "version": "0.17.7",
            "result": {
                "issues": 1,
                "errors": {},
                "risk_score": {"label": "suspicious", "score": 5.5},
                "risks": [{"threat_rule": "bundled_binary"}],
            },
        },
    ]
    report = guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")
    assert report["status"] == "low_risk"
    assert report["finding_count"] == 0
    assert report["low_risk_count"] == 2
    assert report["reviewed_exception_count"] == 2
    assert report["reviewed_exception_risk_count"] == 3
    assert len(report["reviewed_exceptions"]) == 2


def test_guarddog_allowlist_does_not_hide_new_versions_or_unknown_rules():
    packages = [{
        "dependency": "Pygments",
        "version": "2.22.0",
        "result": {
            "issues": 3,
            "errors": {},
            "risk_score": {"label": "suspicious", "score": 6.9},
            "risks": [{"threat_rule": "threat-network-exfiltration"}],
        },
    }]
    assert guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")["status"] == "findings"
    packages[0]["version"] = "2.21.0"
    packages[0]["result"]["risks"].append({"threat_rule": "new-unreviewed-rule"})
    assert guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")["status"] == "findings"
    packages[0]["result"]["risks"] = [
        {"threat_rule": "threat-network-exfiltration"},
        {"threat_rule": "threat-runtime-obfuscation-unicode"},
    ]
    assert guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.3.0")["status"] == "findings"


def test_guarddog_badge_exposes_reviewed_exceptions(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    packages = [
        {
            "dependency": "Pygments",
            "version": "2.21.0",
            "result": {
                "issues": 2,
                "errors": {},
                "risk_score": {"label": "suspicious", "score": 6.9},
                "risks": [
                    {"threat_rule": "threat-network-exfiltration"},
                    {"threat_rule": "threat-runtime-obfuscation-unicode"},
                ],
            },
        },
        {
            "dependency": "ruff",
            "version": "0.17.7",
            "result": {
                "issues": 1,
                "errors": {},
                "risk_score": {"label": "suspicious", "score": 5.5},
                "risks": [{"threat_rule": "bundled_binary"}],
            },
        },
    ]
    report_path.write_text(
        json.dumps(guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")),
        encoding="utf-8",
    )
    badge = badge_document(report_path, "Dependency malware", output)
    assert badge["status"] == "low_risk"
    assert badge["color"] == "yellow"
    assert "2 reviewed exception(s)" in badge["message"]



def test_guarddog_does_not_allowlist_unreviewed_high_risk_yaml_loader():
    packages = [{
        "dependency": "PyYAML",
        "version": "6.0.4",
        "result": {
            "issues": 1,
            "errors": {},
            "risk_score": {"label": "high_risk", "score": 8.8},
            "risks": [{"threat_rule": "threat-runtime-dynamic-loader"}],
        },
    }]
    report = guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")
    assert report["status"] == "findings"
    assert report["finding_count"] == 1
    assert report["reviewed_exception_count"] == 0



def test_guarddog_reviewed_exceptions_never_suppress_high_risk_scores():
    packages = [{
        "dependency": "Pygments",
        "version": "2.21.0",
        "result": {
            "issues": 2,
            "errors": {},
            "risk_score": {"label": "high_risk", "score": 7.1},
            "risks": [
                {"threat_rule": "threat-network-exfiltration"},
                {"threat_rule": "threat-runtime-obfuscation-unicode"},
            ],
        },
    }]
    report = guarddog_report(json.dumps(packages), 0, "dependencies", "GuardDog 3.2.0")
    assert report["status"] == "findings"
    assert report["reviewed_exception_count"] == 0



def test_clamav_execution_failure_remains_red_without_scan_count(tmp_path):
    report_path = tmp_path / "report.json"
    output = tmp_path / "badge.json"
    report = clamav_report("", 2, "source tree", "ClamAV 1.4", "freshclam failed")
    report_path.write_text(json.dumps(report), encoding="utf-8")
    badge = badge_document(report_path, "ClamAV", output)
    assert badge["status"] == "failed"
    assert badge["color"] == "red"
    assert badge["message"].startswith("failed · ")



def test_guarddog_low_risk_cli_exit_is_non_blocking(tmp_path, monkeypatch):
    input_path = tmp_path / "guarddog.json"
    output_path = tmp_path / "normalized.json"
    input_path.write_text(json.dumps([{
        "dependency": "idna",
        "version": "3.22",
        "result": {
            "issues": 1,
            "errors": {},
            "risk_score": {"label": "low", "score": 4.9},
            "risks": [{"threat_rule": "threat-runtime-obfuscation-unicode"}],
        },
    }]), encoding="utf-8")
    monkeypatch.setattr("sys.argv", [
        "security_status.py", "guarddog",
        "--input", str(input_path),
        "--output", str(output_path),
        "--exit-code", "0",
        "--scope", "dependencies",
        "--tool-version", "GuardDog 3.2.0",
    ])
    assert main() == 0
    assert json.loads(output_path.read_text(encoding="utf-8"))["status"] == "low_risk"
