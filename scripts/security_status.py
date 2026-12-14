#!/usr/bin/env python3
"""Normalize security scanner output into trustworthy, timestamped JSON reports."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


GUARDDOG_REVIEWED_ALLOWLIST: dict[tuple[str, str], dict[str, str]] = {
    ("pygments", "2.21.0"): {
        "threat-network-exfiltration": (
            "The Tcl lexer contains the official Tcl documentation URL as static language metadata; "
            "it does not perform a network request."
        ),
        "threat-runtime-obfuscation-unicode": (
            "The APL lexer contains Unicode glyphs as APL language syntax; these are static token "
            "definitions, not runtime obfuscation."
        ),
    },
    ("ruff", "0.17.7"): {
        "bundled_binary": (
            "Ruff is a Rust-based linter distributed as an expected native executable in its "
            "official wheel; this is its intended package format."
        ),
    },
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _base_report(
    scanner: str,
    scope: str,
    tool_version: str,
    status: str,
    finding_count: int | None,
    completed_at: str | None,
    error: str | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": 1,
        "scanner": scanner,
        "status": status,
        "checked_at": completed_at or isoformat(utc_now()),
        "completed_at": completed_at,
        "scope": scope,
        "tool_version": tool_version or "unknown",
        "finding_count": finding_count,
    }
    if scanner == "clamav":
        report["signature_version"] = (
            tool_version.split("/", 1)[1] if "/" in tool_version else None
        )
    if error:
        report["error"] = error[:500]
    return report


def clamav_report(
    output: str,
    exit_code: int,
    scope: str,
    tool_version: str,
    error: str | None = None,
) -> dict[str, Any]:
    infected_match = re.search(r"Infected files:\s*(\d+)", output)
    scanned_match = re.search(r"Scanned files:\s*(\d+)", output)
    if error or exit_code not in (0, 1) or infected_match is None or scanned_match is None:
        report = _base_report(
            "clamav", scope, tool_version, "failed", None, None,
            error or f"ClamAV did not produce a valid scan summary (exit code {exit_code}).",
        )
        report["scanned_file_count"] = int(scanned_match.group(1)) if scanned_match else None
        return report

    scanned_files = int(scanned_match.group(1))
    findings = int(infected_match.group(1))
    if scanned_files <= 0:
        report = _base_report(
            "clamav", scope, tool_version, "failed", findings, None,
            "ClamAV reported zero scanned files; a clean result cannot be established.",
        )
        report["scanned_file_count"] = scanned_files
        return report
    if (exit_code == 0 and findings != 0) or (exit_code == 1 and findings == 0):
        report = _base_report(
            "clamav", scope, tool_version, "failed", findings, None,
            "ClamAV exit code and infected-file count are inconsistent.",
        )
        report["scanned_file_count"] = scanned_files
        return report

    report = _base_report(
        "clamav", scope, tool_version,
        "findings" if findings else "passed", findings, isoformat(utc_now()),
    )
    report["scanned_file_count"] = scanned_files
    return report

def guarddog_report(
    document_text: str,
    exit_code: int,
    scope: str,
    tool_version: str,
) -> dict[str, Any]:
    """Classify GuardDog's package-level risk scores, not raw capability matches."""
    try:
        packages = json.loads(document_text)
        if not isinstance(packages, list) or not packages:
            raise ValueError("GuardDog returned no package results.")

        suspicious_packages = 0
        low_risk_packages = 0
        risk_count = 0
        package_count = 0
        raw_issue_count = 0
        reviewed_exceptions: list[dict[str, Any]] = []
        for package in packages:
            if not isinstance(package, dict):
                raise ValueError("GuardDog package result must be an object.")
            if not isinstance(package.get("dependency"), str) or not package["dependency"]:
                raise ValueError("GuardDog package name is missing.")
            if not isinstance(package.get("version"), str) or not package["version"]:
                raise ValueError("GuardDog package version is missing.")
            result = package.get("result")
            if not isinstance(result, dict):
                raise ValueError("GuardDog package result payload is missing.")

            errors = result.get("errors", {})
            if not isinstance(errors, dict):
                raise ValueError("GuardDog scanner errors must be an object.")
            if errors:
                raise ValueError(f"GuardDog could not run all rules: {list(errors)[:5]}")

            score_data = result.get("risk_score")
            if not isinstance(score_data, dict):
                raise ValueError("GuardDog package risk score is missing.")
            label = score_data.get("label")
            score = score_data.get("score")
            risks = result.get("risks", [])
            issues = result.get("issues")
            if label not in ("no_risks_detected", "low", "suspicious", "high_risk"):
                raise ValueError(f"Unknown GuardDog risk label: {label!r}.")
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 10:
                raise ValueError("GuardDog risk score must be between 0 and 10.")
            if not isinstance(risks, list) or any(not isinstance(item, dict) for item in risks):
                raise ValueError("GuardDog risk entries must be objects in an array.")
            if isinstance(issues, bool) or not isinstance(issues, int) or issues < 0:
                raise ValueError("GuardDog raw issue count is invalid.")

            if label == "no_risks_detected" and (score != 0 or risks):
                raise ValueError("GuardDog no-risk label conflicts with its risk details.")
            if label == "low" and (score >= 5 or not risks):
                raise ValueError("GuardDog low-risk label conflicts with its risk details.")
            if label == "suspicious" and (not 5 <= score < 7 or not risks):
                raise ValueError("GuardDog suspicious label conflicts with its risk details.")
            if label == "high_risk" and (score < 7 or not risks):
                raise ValueError("GuardDog high-risk label conflicts with its risk details.")

            package_count += 1
            raw_issue_count += issues
            risk_count += len(risks)
            if label in ("suspicious", "high_risk"):
                package_name = package["dependency"].lower()
                reviewed_rules = (
                    GUARDDOG_REVIEWED_ALLOWLIST.get((package_name, package["version"]), {})
                    if tool_version == "GuardDog 3.2.0" and label == "suspicious"
                    else {}
                )
                rule_ids = [risk.get("threat_rule") for risk in risks]
                if rule_ids and all(rule_id in reviewed_rules for rule_id in rule_ids):
                    low_risk_packages += 1
                    reviewed_exceptions.append({
                        "package": package["dependency"],
                        "version": package["version"],
                        "rules": [
                            {"id": rule_id, "justification": reviewed_rules[rule_id]}
                            for rule_id in sorted(set(rule_ids))
                        ],
                    })
                else:
                    suspicious_packages += 1
            elif label == "low":
                low_risk_packages += 1

        if exit_code != 0:
            raise ValueError(f"GuardDog exited with code {exit_code}.")
    except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return _base_report("guarddog", scope, tool_version, "failed", None, None, str(exc))

    if suspicious_packages:
        status = "findings"
    elif low_risk_packages:
        status = "low_risk"
    else:
        status = "passed"

    report = _base_report(
        "guarddog",
        scope,
        tool_version,
        status,
        suspicious_packages,
        isoformat(utc_now()),
    )
    report.update(
        package_count=package_count,
        risk_count=risk_count,
        low_risk_count=low_risk_packages,
        raw_issue_count=raw_issue_count,
        reviewed_exception_count=len(reviewed_exceptions),
        reviewed_exception_risk_count=sum(len(item["rules"]) for item in reviewed_exceptions),
        reviewed_exceptions=reviewed_exceptions,
    )
    return report

def pip_audit_report(
    document_text: str,
    exit_code: int,
    scope: str,
    tool_version: str,
) -> dict[str, Any]:
    """Count unique package/version/advisory tuples from pip-audit JSON."""
    try:
        document = json.loads(document_text)
        dependencies = document["dependencies"]
        if not isinstance(dependencies, list) or not dependencies:
            raise ValueError("pip-audit returned no dependency records.")
        unique_findings: set[tuple[str, str, str]] = set()
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                raise ValueError("pip-audit dependency entries must be objects.")
            name = dependency.get("name")
            version = dependency.get("version")
            if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                raise ValueError("pip-audit dependency identity is incomplete.")
            vulnerabilities = dependency.get("vulns", [])
            if not isinstance(vulnerabilities, list) or any(not isinstance(item, dict) for item in vulnerabilities):
                raise ValueError("pip-audit vulnerability entries must be objects in an array.")
            for vulnerability in vulnerabilities:
                vulnerability_id = vulnerability.get("id")
                if not isinstance(vulnerability_id, str) or not vulnerability_id:
                    raise ValueError("pip-audit vulnerability identifier is missing.")
                unique_findings.add((name.lower(), version, vulnerability_id))
        if exit_code not in (0, 1):
            raise ValueError(f"pip-audit exited with code {exit_code}.")
        findings = len(unique_findings)
        if exit_code == 1 and findings == 0:
            raise ValueError("pip-audit failed without reporting vulnerability findings.")
    except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return _base_report("pip-audit", scope, tool_version, "failed", None, None, str(exc))
    return _base_report(
        "pip-audit", scope, tool_version,
        "findings" if findings else "passed", findings, isoformat(utc_now()),
    )

def badge_document(
    report_path: Path,
    label: str,
    output_path: Path,
    max_age_hours: int = 192,
) -> dict[str, Any]:
    status = "unknown"
    message = "report unavailable"
    color = "lightgrey"
    badge_checked_at: str | None = None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict) or report.get("schema_version") != 1:
            raise ValueError("Unsupported or malformed report schema.")
        if report.get("scanner") not in ("clamav", "guarddog", "pip-audit"):
            raise ValueError("Unknown scanner in report.")
        if not isinstance(report.get("scope"), str) or not report["scope"].strip():
            raise ValueError("Report scan scope is missing.")
        if not isinstance(report.get("tool_version"), str) or not report["tool_version"].strip():
            raise ValueError("Report tool version is missing.")
        report_status = report.get("status")
        if report_status not in ("passed", "low_risk", "findings", "failed"):
            status, message, color = "unknown", "not checked", "lightgrey"
        else:
            checked_at = datetime.fromisoformat(report["checked_at"].replace("Z", "+00:00"))
            if checked_at.tzinfo is None:
                raise ValueError("Report timestamp has no timezone.")
            badge_checked_at = isoformat(checked_at)
            age = utc_now() - checked_at.astimezone(timezone.utc)
            if age < timedelta(0):
                raise ValueError("Report timestamp is in the future.")
            count = report.get("finding_count")
            if report_status == "failed":
                if count is not None and (
                    isinstance(count, bool) or not isinstance(count, int) or count < 0
                ):
                    raise ValueError("Report finding count is invalid.")
            elif isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("Report finding count is invalid.")
            if report.get("scanner") == "clamav" and report_status in ("passed", "findings"):
                scanned_file_count = report.get("scanned_file_count")
                if (
                    isinstance(scanned_file_count, bool)
                    or not isinstance(scanned_file_count, int)
                    or scanned_file_count <= 0
                ):
                    raise ValueError("ClamAV report must include a positive scanned-file count.")
            low_risk_count = report.get("low_risk_count", 0)
            if isinstance(low_risk_count, bool) or not isinstance(low_risk_count, int) or low_risk_count < 0:
                raise ValueError("Report low-risk package count is invalid.")
            if report_status == "passed" and (count != 0 or low_risk_count != 0):
                raise ValueError("A clean report cannot contain findings or low-risk packages.")
            if report_status == "low_risk" and (count != 0 or low_risk_count == 0):
                raise ValueError("A low-risk report must contain low-risk packages only.")
            if report_status == "findings" and count == 0:
                raise ValueError("A findings report must contain at least one finding.")
            if report_status in ("passed", "low_risk", "findings"):
                completed_at = datetime.fromisoformat(report["completed_at"].replace("Z", "+00:00"))
                if completed_at.tzinfo is None or completed_at > checked_at:
                    raise ValueError("Report completion timestamp is invalid.")
            if age > timedelta(hours=max_age_hours):
                timestamp = checked_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                status, message, color = "unknown", f"stale · {timestamp}", "lightgrey"
            else:
                status = report_status
                timestamp = checked_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if status == "passed":
                    message = (
                        f"no suspicious packages · {timestamp}"
                        if report.get("scanner") == "guarddog"
                        else f"clean · {timestamp}"
                    )
                    color = "brightgreen"
                elif status == "low_risk":
                    reviewed_count = report.get("reviewed_exception_count", 0)
                    ordinary_low_risk_count = max(0, low_risk_count - reviewed_count)
                    if reviewed_count:
                        message = (
                            f"{reviewed_count} reviewed exception(s), "
                            f"{ordinary_low_risk_count} low-risk package(s) · {timestamp}"
                        )
                    else:
                        message = f"{low_risk_count} low-risk package(s) · {timestamp}"
                    color = "yellow"
                elif status == "findings":
                    message = (
                        f"{count} suspicious package(s) · {timestamp}"
                        if report.get("scanner") == "guarddog"
                        else f"{count} finding(s) · {timestamp}"
                    )
                    color = "orange"
                else:
                    message, color = f"failed · {timestamp}", "red"
    except (AttributeError, OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        pass
    badge = {
        "schemaVersion": 1,
        "label": label,
        "message": message,
        "color": color,
        "status": status,
        "checked_at": badge_checked_at,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(badge, indent=2) + "\n", encoding="utf-8")
    return badge




def refresh_badge_document(
    input_path: Path,
    output_path: Path,
    label: str,
    max_age_hours: int = 192,
) -> dict[str, Any]:
    status = "unknown"
    message = "report unavailable"
    color = "lightgrey"
    checked_at_text: str | None = None
    try:
        badge = json.loads(input_path.read_text(encoding="utf-8"))
        if not isinstance(badge, dict) or badge.get("schemaVersion") != 1:
            raise ValueError("Unsupported badge schema.")
        label = badge.get("label") or label
        checked_at_text = badge.get("checked_at")
        status = badge.get("status", "unknown")
        if status == "unknown":
            message = badge.get("message", "not checked")
            color = "lightgrey"
        elif status not in ("passed", "low_risk", "findings", "failed") or not checked_at_text:
            status, message, color = "unknown", "not checked", "lightgrey"
            checked_at_text = None
        else:
            checked_at = datetime.fromisoformat(checked_at_text.replace("Z", "+00:00"))
            if checked_at.tzinfo is None:
                raise ValueError("Badge timestamp has no timezone.")
            age = utc_now() - checked_at.astimezone(timezone.utc)
            if age < timedelta(0):
                raise ValueError("Badge timestamp is in the future.")
            if age > timedelta(hours=max_age_hours):
                timestamp = checked_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                status, message, color = "unknown", f"stale · {timestamp}", "lightgrey"
            else:
                message = badge.get("message", "report unavailable")
                color = badge.get("color", "lightgrey")
    except (AttributeError, OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        status, message, color = "unknown", "report unavailable", "lightgrey"
        checked_at_text = None

    refreshed = {
        "schemaVersion": 1,
        "label": label,
        "message": message,
        "color": color,
        "status": status,
        "checked_at": checked_at_text,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(refreshed, indent=2) + "\n", encoding="utf-8")
    return refreshed

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    for command in ("clamav", "guarddog", "pip-audit"):
        sub = subparsers.add_parser(command)
        sub.add_argument("--input", required=True, type=Path)
        sub.add_argument("--output", required=True, type=Path)
        sub.add_argument("--exit-code", required=True, type=int)
        sub.add_argument("--scope", required=True)
        sub.add_argument("--tool-version", default="unknown")
        if command == "clamav":
            sub.add_argument("--error")

    for command in ("badge", "refresh"):
        badge = subparsers.add_parser(command)
        badge.add_argument("--input", required=True, type=Path)
        badge.add_argument("--output", required=True, type=Path)
        badge.add_argument("--label", required=True)
        badge.add_argument("--max-age-hours", type=int, default=192)

    args = parser.parse_args()
    if args.command == "badge":
        badge_document(args.input, args.label, args.output, args.max_age_hours)
        return 0
    if args.command == "refresh":
        refresh_badge_document(args.input, args.output, args.label, args.max_age_hours)
        return 0

    try:
        raw = args.input.read_text(encoding="utf-8")
    except OSError as exc:
        raw = ""
        if args.command == "clamav":
            report = clamav_report(raw, 2, args.scope, args.tool_version, str(exc))
        elif args.command == "guarddog":
            report = guarddog_report(raw, 2, args.scope, args.tool_version)
        else:
            report = pip_audit_report(raw, 2, args.scope, args.tool_version)
    else:
        if args.command == "clamav":
            report = clamav_report(raw, args.exit_code, args.scope, args.tool_version, args.error)
        elif args.command == "guarddog":
            report = guarddog_report(raw, args.exit_code, args.scope, args.tool_version)
        else:
            report = pip_audit_report(raw, args.exit_code, args.scope, args.tool_version)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] in ("passed", "low_risk") else 1


if __name__ == "__main__":
    sys.exit(main())
