# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import json

import pytest

from scripts.validate_security_badges import (
    EXPECTED,
    extract_markdown_badges,
    validate_badge_url,
    validate_status_document,
    unwrap_github_image_proxy,
)


def test_readme_badge_urls_decode_exactly_once_and_match_expected_endpoints():
    markdown = "\n".join(
        f"[![{label}](https://img.shields.io/endpoint?url="
        f"{endpoint.replace(':', '%3A').replace('/', '%2F')})](workflow)"
        for label, endpoint in EXPECTED.items()
    )
    badges = extract_markdown_badges(markdown)
    assert set(badges) == set(EXPECTED)
    for label, badge_url in badges.items():
        assert validate_badge_url(label, badge_url) == EXPECTED[label]


def test_readme_rejects_missing_or_duplicate_security_badges():
    with pytest.raises(ValueError, match="missing security badges"):
        extract_markdown_badges("[![ClamAV](https://img.shields.io/endpoint?url=x)](workflow)")
    markdown = (
        "[![ClamAV](https://img.shields.io/endpoint?url=x)](workflow) "
        "[![ClamAV](https://img.shields.io/endpoint?url=x)](workflow)"
    )
    with pytest.raises(ValueError, match="more than one"):
        extract_markdown_badges(markdown)


@pytest.mark.parametrize(
    "url",
    [
        "https://img.shields.io/endpoint?url=https%253A%252F%252Fraw.githubusercontent.com%252Fmariuszjarota%252Fselfhosted-runner-kit%252Fsecurity-status%252Fdependency-malware.json",
        "https://img.shields.io/endpoint?url=https%3A%2F%2Fexample.com%2Fwrong.json",
        "https://img.shields.io/endpoint?url=x&url=y",
        "https://img.shields.io/badge/endpoint?url=x",
    ],
)
def test_badge_url_rejects_double_encoding_wrong_target_or_invalid_parameters(url):
    with pytest.raises(ValueError):
        validate_badge_url("Dependency malware", url)


def test_status_document_accepts_low_risk_and_requires_valid_shields_schema():
    payload = json.dumps({
        "schemaVersion": 1,
        "label": "Dependency malware",
        "message": "2 reviewed exceptions, 2 low-risk packages · 2026-12-14 02:02 UTC",
        "color": "yellow",
        "status": "low_risk",
        "checked_at": "2026-12-14T02:02:15Z",
    }).encode()
    assert validate_status_document("Dependency malware", payload)["status"] == "low_risk"


@pytest.mark.parametrize(
    "changes",
    [
        {"schemaVersion": 2},
        {"label": "Wrong label"},
        {"message": ""},
        {"color": "not-a-color"},
        {"status": "passed", "color": "red"},
        {"status": "findings", "color": "brightgreen"},
        {"status": "unknown", "color": "brightgreen"},
        {"checked_at": "2026-12-14T02:02:15+01:00"},
    ],
)
def test_status_document_rejects_invalid_or_greenwashed_payloads(changes):
    document = {
        "schemaVersion": 1,
        "label": "Dependency malware",
        "message": "status · 2026-12-14 02:02 UTC",
        "color": "yellow",
        "status": "low_risk",
        "checked_at": "2026-12-14T02:02:15Z",
    }
    document.update(changes)
    with pytest.raises(ValueError):
        validate_status_document("Dependency malware", json.dumps(document).encode())



def test_github_camo_proxy_is_decoded_before_comparing_the_rendered_badge():
    original = (
        "https://img.shields.io/endpoint?url="
        "https%3A%2F%2Fraw.githubusercontent.com%2Fmariuszjarota%2Fselfhosted-runner-kit"
        "%2Fsecurity-status%2Fdependency-malware.json"
    )
    camo_url = f"https://camo.githubusercontent.com/abc123/{original.encode().hex()}"
    assert unwrap_github_image_proxy(camo_url) == original


@pytest.mark.parametrize(
    "url",
    [
        "https://camo.githubusercontent.com/hash/not-hex",
        "https://camo.githubusercontent.com/hash/00",
        "https://camo.githubusercontent.com/hash/68747470733a2f2f6578616d706c652e636f6d",
    ],
)
def test_github_camo_proxy_rejects_malformed_or_unexpected_targets(url):
    with pytest.raises(ValueError):
        unwrap_github_image_proxy(url)
