# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import pytest

from app.version import (
    DEV_VERSION, VersionError, artifact_name, eligible_release, installed_version,
    parse_version, select_latest,
)


def release(tag, *, draft=False, prerelease=False, assets=True):
    names = [f"selfhosted-runner-kit-{tag.lstrip('v')}.tar.gz", "SHA256SUMS"] if assets else []
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease,
            "assets": [{"name": name} for name in names]}


@pytest.mark.parametrize("text", ["1.2.3", "v1.2.3", "0.0.0-dev", "1.0.0-rc.1+build.5", "10.20.30"])
def test_valid_versions_parse(text):
    assert parse_version(text, allow_v_prefix=True)


@pytest.mark.parametrize("text", [
    "", "1", "1.2", "1.2.3.4", "01.2.3", "1.02.3", "1.2.03", "1.2.3-", "1.2.3-01", "1.2.3+",
    "latest", "v1.2.3", " ", "1.2.3 beta", "1.2.3-rc..1", "x" * 80, None, 123,
])
def test_invalid_versions_are_rejected(text):
    with pytest.raises(VersionError):
        parse_version(text)


def test_v_prefix_requires_opt_in_and_is_stripped_once():
    with pytest.raises(VersionError):
        parse_version("v1.2.3")
    with pytest.raises(VersionError):
        parse_version("vv1.2.3", allow_v_prefix=True)
    assert str(parse_version("v1.2.3", allow_v_prefix=True)) == "1.2.3"


def test_semver_specification_precedence_chain():
    chain = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
             "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.1.0", "2.0.0"]
    versions = [parse_version(item) for item in chain]
    assert versions == sorted(versions)
    for lower, higher in zip(versions, versions[1:]):
        assert lower < higher and higher > lower and lower != higher


def test_numeric_components_are_not_compared_as_text():
    assert parse_version("1.10.0") > parse_version("1.9.0")
    assert parse_version("1.0.0-rc.10") > parse_version("1.0.0-rc.9")
    assert parse_version("1.0.0-rc.1") < parse_version("1.0.0")


def test_build_metadata_is_ignored_for_precedence():
    assert parse_version("1.0.0+a") == parse_version("1.0.0+b")
    assert hash(parse_version("1.0.0+a")) == hash(parse_version("1.0.0+b"))
    assert not parse_version("1.0.0+a") < parse_version("1.0.0+b")


def test_development_version_ranks_below_every_release():
    dev = parse_version(DEV_VERSION)
    assert dev < parse_version("0.0.1") and dev < parse_version("0.0.0")


def test_installed_version_reads_packaged_file(tmp_path):
    path = tmp_path / "VERSION"
    path.write_text("1.4.2\n")
    result = installed_version(path)
    assert (result.raw, result.development, str(result.parsed)) == ("1.4.2", False, "1.4.2")


@pytest.mark.parametrize("content", [None, "", "garbage", "1.2", "\xff\xfe"])
def test_installed_version_falls_back_to_development_marker(tmp_path, content):
    path = tmp_path / "VERSION"
    if content is not None:
        path.write_bytes(content.encode("latin-1"))
    result = installed_version(path)
    assert result.raw == DEV_VERSION and result.development and result.parsed is not None


def test_dev_marker_in_file_is_flagged_as_development(tmp_path):
    path = tmp_path / "VERSION"
    path.write_text(DEV_VERSION)
    assert installed_version(path).development


def test_repository_version_file_is_the_development_marker():
    assert installed_version().raw == DEV_VERSION


def test_eligibility_rules():
    assert str(eligible_release(release("v1.2.3"))) == "1.2.3"
    assert eligible_release(release("v1.2.3", draft=True)) is None
    assert eligible_release(release("v1.2.3", prerelease=True)) is None
    assert eligible_release(release("v1.2.3-rc.1")) is None      # flag lies, tag does not
    assert eligible_release(release("v1.2.3+meta")) is None
    assert eligible_release(release("latest")) is None
    assert eligible_release(release("v1.2.3", assets=False)) is None
    assert eligible_release("not a release") is None
    broken = release("v1.2.3")
    broken["assets"] = [{"name": "SHA256SUMS"}]
    assert eligible_release(broken) is None
    broken["assets"] = "nope"
    assert eligible_release(broken) is None


def test_select_latest_uses_semver_not_listing_order():
    releases = [release("v1.9.1"), release("v2.0.0"), release("v1.10.0"), release("v2.0.0-rc.1")]
    chosen, version, skipped = select_latest(releases)
    assert str(version) == "2.0.0" and chosen["tag_name"] == "v2.0.0" and skipped == 0


def test_select_latest_ignores_unstable_and_counts_releases_without_artifacts():
    releases = [release("v3.0.0", assets=False), release("v2.5.0", prerelease=True),
                release("v2.4.0", draft=True), release("v2.1.0"), release("weird")]
    chosen, version, skipped = select_latest(releases)
    assert str(version) == "2.1.0" and skipped == 1 and chosen["tag_name"] == "v2.1.0"


@pytest.mark.parametrize("payload", [[], None, {}, "x", [None, 3, "a"]])
def test_select_latest_handles_empty_or_malformed_payloads(payload):
    assert select_latest(payload) == (None, None, 0)


def test_artifact_name_is_deterministic():
    assert artifact_name(parse_version("1.2.3")) == "selfhosted-runner-kit-1.2.3.tar.gz"
    assert artifact_name("1.2.3") == "selfhosted-runner-kit-1.2.3.tar.gz"
