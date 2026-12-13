# Copyright (C) 2026 Mariusz Jarota
# SPDX-License-Identifier: GPL-2.0
import re
import requests


class GitHubError(RuntimeError):
    pass


def parse_target(url: str):
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", url.strip())
    if not match:
        raise ValueError("Use a canonical https://github.com/OWNER/REPOSITORY URL.")
    owner, repo = match.groups()
    if repo.lower() in {"settings", "issues", "pulls", "actions"}:
        raise ValueError("The URL must point to a repository.")
    return "repo", f"{owner}/{repo}", f"https://github.com/{owner}/{repo}"


def parse_org(url: str):
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/?", url.strip())
    if not match:
        raise ValueError("Use a canonical https://github.com/ORGANIZATION URL.")
    org = match.group(1)
    return "org", org, f"https://github.com/{org}"


def api_request(method, endpoint, pat, api_url, **kwargs):
    response = requests.request(method, api_url + endpoint, timeout=20,
        headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer " + pat,
                 "X-GitHub-Api-Version": "2022-11-28"}, **kwargs)
    if response.status_code >= 400:
        try:
            message = response.json().get("message", response.status_code)
        except ValueError:
            message = response.status_code
        raise GitHubError(f"GitHub API request failed: {message}")
    return response.json() if response.content else {}


def registration_token(scope, target, pat, api_url):
    endpoint = f"/repos/{target}/actions/runners/registration-token" if scope == "repo" else f"/orgs/{target}/actions/runners/registration-token"
    return api_request("POST", endpoint, pat, api_url)["token"]


def list_runners(scope, target, pat, api_url):
    endpoint = f"/repos/{target}/actions/runners" if scope == "repo" else f"/orgs/{target}/actions/runners"
    return api_request("GET", endpoint, pat, api_url).get("runners", [])


def unregister_runner(scope, target, runner_id, pat, api_url):
    endpoint = f"/repos/{target}/actions/runners/{runner_id}" if scope == "repo" else f"/orgs/{target}/actions/runners/{runner_id}"
    return api_request("DELETE", endpoint, pat, api_url)
