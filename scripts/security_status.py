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
    match = re.search(r"Infected files:\s*(\d+)", output)
    if error or exit_code not in (0, 1) or match is None:
        return _base_report(
            "clamav", scope, tool_version, "failed", None, None,
            error or f"ClamAV did not produce a valid summary (exit code {exit_code}).",
        )
    findings = int(match.group(1))
    if (exit_code == 0 and findings != 0) or (exit_code == 1 and findings == 0):
        return _base_report(
            "clamav", scope, tool_version, "failed", findings, None,
            "ClamAV exit code and infected-file count are inconsistent.",
        )
    return _base_report(
        "clamav", scope, tool_version,
        "findings" if findings else "passed", findings, isoformat(utc_now()),
    )


def guarddog_report(
    sarif: str,
    exit_code: int,
    scope: str,
    tool_version: str,
) -> dict[str, Any]:
    try:
        document = json.loads(sarif)
        runs = document["runs"]
        if not isinstance(runs, list) or not runs:
            raise ValueError("SARIF contains no runs.")
        results = []
        for run in runs:
            run_results = run.get("results", [])
            if not isinstance(run_results, list):
                raise ValueError("SARIF results must be an array.")
            if not isinstance(run, dict) or any(not isinstance(item, dict) for item in run_results):
                raise ValueError("SARIF run and result entries must be objects.")
            results.extend(run_results)
        if exit_code not in (0, 1):
            raise ValueError(f"GuardDog exited with code {exit_code}.")
        if exit_code == 1 and not results:
            raise ValueError("GuardDog reported failure without SARIF findings.")
    except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return _base_report("guarddog", scope, tool_version, "failed", None, None, str(exc))
    findings = len(results)
    return _base_report(
        "guarddog", scope, tool_version,
        "findings" if findings else "passed", findings, isoformat(utc_now()),
    )


def pip_audit_report(
    document_text: str,
    exit_code: int,
    scope: str,
    tool_version: str,
) -> dict[str, Any]:
    try:
        document = json.loads(document_text)
        dependencies = document["dependencies"]
        if not isinstance(dependencies, list) or not dependencies:
            raise ValueError("pip-audit returned no dependency records.")
        findings = 0
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                raise ValueError("pip-audit dependency entries must be objects.")
            vulnerabilities = dependency.get("vulns", [])
            if not isinstance(vulnerabilities, list) or any(not isinstance(item, dict) for item in vulnerabilities):
                raise ValueError("pip-audit vulnerability entries must be objects in an array.")
            findings += len(vulnerabilities)
        if exit_code not in (0, 1):
            raise ValueError(f"pip-audit exited with code {exit_code}.")
        if exit_code == 1 and findings == 0:
            raise ValueError("pip-audit failed without reporting vulnerability findings.")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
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
        if report_status not in ("passed", "findings", "failed"):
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
            if report_status == "passed" and count != 0:
                raise ValueError("A clean report cannot contain findings.")
            if report_status == "findings" and count == 0:
                raise ValueError("A findings report must contain at least one finding.")
            if report_status in ("passed", "findings"):
                completed_at = datetime.fromisoformat(report["completed_at"].replace("Z", "+00:00"))
                if completed_at.tzinfo is None or completed_at > checked_at:
                    raise ValueError("Report completion timestamp is invalid.")
            if age > timedelta(hours=max_age_hours):
                status, message, color = "unknown", "stale", "lightgrey"
            else:
                status = report_status
                timestamp = checked_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if status == "passed":
                    message, color = f"clean · {timestamp}", "brightgreen"
                elif status == "findings":
                    message, color = f"{count} finding(s) · {timestamp}", "orange"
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
        elif status not in ("passed", "findings", "failed") or not checked_at_text:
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
                status, message, color = "unknown", "stale", "lightgrey"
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
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
