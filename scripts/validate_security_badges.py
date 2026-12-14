#!/usr/bin/env python3
"""Validate the rendered README security badges and their live Shields endpoints."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


REPOSITORY = "mariuszjarota/selfhosted-runner-kit"
RAW_BASE = f"https://raw.githubusercontent.com/{REPOSITORY}/security-status"
EXPECTED = {
    "ClamAV": f"{RAW_BASE}/clamav.json",
    "Dependency malware": f"{RAW_BASE}/dependency-malware.json",
    "Dependency vulnerabilities": f"{RAW_BASE}/dependency-vulnerabilities.json",
}
VALID_COLORS = {
    "brightgreen", "green", "yellowgreen", "yellow", "orange", "red",
    "blue", "lightgrey", "success", "important", "critical", "informational",
    "inactive", "blueviolet", "ff69b4", "9cf",
}
BADGE_PATTERN = re.compile(r"!\[([^\]]+)\]\((https://img\.shields\.io/endpoint\?[^)]+)\)")


class ImageParser(HTMLParser):
    """Collect rendered Markdown image alt text and source URLs."""

    def __init__(self) -> None:
        super().__init__()
        self.images: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "img":
            return
        attributes = dict(attrs)
        alt = attributes.get("alt")
        src = attributes.get("src")
        if alt and src:
            self.images.setdefault(alt, []).append(src)


def extract_markdown_badges(markdown: str) -> dict[str, str]:
    badges: dict[str, str] = {}
    for label, url in BADGE_PATTERN.findall(markdown):
        if label in EXPECTED:
            if label in badges:
                raise ValueError(f"README contains more than one {label!r} endpoint badge.")
            badges[label] = url
    missing = set(EXPECTED) - set(badges)
    if missing:
        raise ValueError(f"README is missing security badges: {', '.join(sorted(missing))}.")
    return badges


def validate_badge_url(label: str, badge_url: str) -> str:
    parsed = urlsplit(badge_url)
    if parsed.scheme != "https" or parsed.netloc != "img.shields.io" or parsed.path != "/endpoint":
        raise ValueError(f"{label}: expected the Shields endpoint API URL.")
    parameters = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    if set(parameters) != {"url"} or len(parameters["url"]) != 1:
        raise ValueError(f"{label}: Shields endpoint must have exactly one url query parameter.")
    endpoint = parameters["url"][0]
    if endpoint != EXPECTED[label]:
        raise ValueError(
            f"{label}: endpoint URL mismatch after one decode; expected {EXPECTED[label]!r}, "
            f"got {endpoint!r} from badge URL {badge_url!r}."
        )
    return endpoint


def unwrap_github_image_proxy(rendered_url: str) -> str:
    """Decode GitHub's Camo image proxy URL to the original external image URL."""
    parsed = urlsplit(rendered_url)
    if parsed.netloc != "camo.githubusercontent.com":
        return rendered_url
    segments = parsed.path.strip("/").split("/")
    if len(segments) != 2 or not re.fullmatch(r"[0-9a-fA-F]+", segments[1]):
        raise ValueError("GitHub rendered an unrecognized Camo image proxy URL.")
    try:
        original_url = bytes.fromhex(segments[1]).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("GitHub Camo URL does not contain a valid encoded image URL.") from exc
    if not original_url.startswith("https://img.shields.io/endpoint?"):
        raise ValueError("GitHub Camo URL does not point to the expected Shields endpoint.")
    return original_url


def validate_status_document(label: str, payload: bytes) -> dict[str, object]:
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label}: endpoint did not return valid UTF-8 JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"{label}: endpoint JSON must be an object.")
    required = {"schemaVersion", "label", "message", "color"}
    missing = required - set(document)
    if missing:
        raise ValueError(f"{label}: endpoint JSON is missing {', '.join(sorted(missing))}.")
    if document["schemaVersion"] != 1 or isinstance(document["schemaVersion"], bool):
        raise ValueError(f"{label}: schemaVersion must be integer 1.")
    if document["label"] != label:
        raise ValueError(f"{label}: endpoint label does not match README.")
    if not isinstance(document["message"], str) or not document["message"].strip():
        raise ValueError(f"{label}: endpoint message must be a non-empty string.")
    color = document["color"]
    if not isinstance(color, str) or not (
        color.lower() in VALID_COLORS or re.fullmatch(r"#[0-9a-fA-F]{3,8}", color)
    ):
        raise ValueError(f"{label}: endpoint color is not a valid Shields color.")
    status = document.get("status")
    if not isinstance(status, str) or status not in {"passed", "low_risk", "findings", "failed", "unknown"}:
        raise ValueError(f"{label}: missing or invalid explicit status.")
    if status == "unknown" and color != "lightgrey":
        raise ValueError(f"{label}: unknown status must not use a success color.")
    if status == "passed" and color not in {"brightgreen", "green", "success"}:
        raise ValueError(f"{label}: passed status must use a success color.")
    if status in {"findings", "failed"} and color in {"brightgreen", "green", "success"}:
        raise ValueError(f"{label}: non-clean status must never use a success color.")
    checked_at = document.get("checked_at")
    if status != "unknown" and (
        not isinstance(checked_at, str)
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", checked_at)
    ):
        raise ValueError(f"{label}: checked_at must be an unambiguous UTC timestamp.")
    return document


def request_bytes(url: str, token: str | None, *, method: str = "GET", data: bytes | None = None) -> tuple[bytes, str]:
    headers = {"User-Agent": "selfhosted-runner-kit-security-badge-validator/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if method == "POST":
        headers["Accept"] = "application/vnd.github+json"
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urlopen(request, timeout=20) as response:
                return response.read(), response.headers.get("Content-Type", "")
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"Request failed for {url}: {last_error}") from last_error


def validate_rendered_badges(markdown: str, token: str | None) -> None:
    markdown_badges = extract_markdown_badges(markdown)
    render_payload = json.dumps(
        {"text": markdown, "mode": "gfm", "context": REPOSITORY}
    ).encode("utf-8")
    rendered_html, content_type = request_bytes(
        "https://api.github.com/markdown", token, method="POST", data=render_payload
    )
    if "text/html" not in content_type and not rendered_html.lstrip().startswith(b"<"):
        raise ValueError("GitHub Markdown API did not return rendered HTML.")
    parser = ImageParser()
    parser.feed(rendered_html.decode("utf-8"))
    for label, markdown_url in markdown_badges.items():
        rendered_urls = parser.images.get(label, [])
        if len(rendered_urls) != 1:
            raise ValueError(
                f"GitHub's rendered README must contain exactly one {label!r} image; "
                f"found {len(rendered_urls)}."
            )
        rendered_url = rendered_urls[0]
        source_url = unwrap_github_image_proxy(rendered_url)
        if source_url != markdown_url:
            raise ValueError(
                f"{label}: GitHub rendered a different badge URL than the Markdown source; "
                f"Markdown={markdown_url!r}, rendered source={source_url!r}, "
                f"GitHub image proxy={rendered_url!r}."
            )

        endpoint = validate_badge_url(label, source_url)
        endpoint_payload, _ = request_bytes(endpoint, None)
        document = validate_status_document(label, endpoint_payload)
        if document["status"] == "low_risk" and document["color"] != "yellow":
            raise ValueError(f"{label}: low-risk results must remain visibly yellow.")

        image_payload, image_type = request_bytes(source_url, None)
        image_text = image_payload.decode("utf-8", errors="replace").lower()
        if "image/svg+xml" not in image_type or "<svg" not in image_text:
            raise ValueError(f"{label}: Shields did not return an SVG badge (Content-Type: {image_type}).")
        if "custom badge invalid query parameter" in image_text:
            raise ValueError(f"{label}: Shields rejected the rendered badge URL.")
        proxy_payload, proxy_type = request_bytes(rendered_url, None)
        if "image/svg+xml" not in proxy_type or "<svg" not in proxy_payload.decode("utf-8", errors="replace").lower():
            raise ValueError(
                f"{label}: GitHub Camo did not return the rendered SVG badge (Content-Type: {proxy_type})."
            )
        print(f"OK: {label}: {document['status']} ({document['checked_at'] or 'timestamp unavailable'})")


def main() -> int:
    readme_path = os.environ.get("README_PATH", "README.md")
    try:
        with open(readme_path, encoding="utf-8") as readme_file:
            markdown = readme_file.read()
        validate_rendered_badges(markdown, os.environ.get("GITHUB_TOKEN"))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Security badge validation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
