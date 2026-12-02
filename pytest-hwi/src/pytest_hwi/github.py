"""Minimal GitHub API client for setting commit statuses, using only the standard library.

A token goes only to the host it's for: `GH_TOKEN` / `GITHUB_TOKEN` to `api.github.com`, and `GH_ENTERPRISE_TOKEN`
to the host `HWI_GITHUB_API` names, as `gh` does.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

#: Names the API base URL, for an origin not on github.com (GitHub Enterprise, an SSH host alias, a test server).
API_ENV = "HWI_GITHUB_API"
#: github.com's API.
GITHUB_API = "https://api.github.com"
#: Token variables for github.com's API, in the order `gh` reads them.
GITHUB_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
#: Token variables for any other API host (GitHub Enterprise), in the order `gh` reads them.
ENTERPRISE_TOKEN_VARS = ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
#: GitHub's limit on a commit status description.
MAX_DESCRIPTION = 140

_REMOTE_RES = [
    re.compile(r"^(?:ssh://)?[^@/]+@(?P<host>[^:/]+)(?::\d+)?[:/](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"),
    re.compile(r"^https?://(?:[^@/]+@)?(?P<host>[^/:]+)(?::\d+)?/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"),
]


class GitHubError(Exception):
    """A GitHub call failed, or can't be made safely; the message says why, for the user."""


@dataclass(frozen=True)
class Repo:
    """A repository on a git host, as the remote URL names it."""

    host: str
    owner: str
    name: str
    #: Whether the remote is an SSH URL, whose host may be an alias from the SSH config.
    ssh: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class Token:
    """An API token, and where it came from (for error messages)."""

    value: str
    source: str


def parse_remote(url: str) -> Repo | None:
    """Parse a git remote URL (`git@host:owner/repo.git`, `https://host/owner/repo`, ...) into a `Repo`."""
    for ssh, pattern in zip((True, False), _REMOTE_RES, strict=True):
        m = pattern.match(url.strip())
        if m:
            return Repo(m["host"], m["owner"], m["repo"], ssh=ssh)
    return None


def api_base(repo: Repo) -> str:
    """Return the API base URL for `repo`: `HWI_GITHUB_API` if set, else github.com's for a github.com origin.

    An SSH origin on `ssh.github.com` (GitHub's SSH over port 443) counts as github.com.

    Any other origin host raises `GitHubError`: only `HWI_GITHUB_API` can say which API (and so which token) an
    unknown host gets.
    """
    override = os.environ.get(API_ENV)
    if override:
        parts = urlsplit(override)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise GitHubError(f"{API_ENV} must be an http(s) URL, like {GITHUB_API} (got {override!r})")
        return override.rstrip("/")
    if repo.host == "github.com" or (repo.ssh and repo.host == "ssh.github.com"):
        return GITHUB_API
    real = ssh_hostname(repo.host) if repo.ssh else None
    if real == "github.com":
        raise GitHubError(f"origin's host {repo.host} is an SSH alias for github.com: set {API_ENV}={GITHUB_API}")
    alias = f" (an SSH alias for {real})" if real and real != repo.host else ""
    message = (
        f"origin is on {repo.host}{alias}, not github.com, so hwi publish doesn't know its API. "
        f"For GitHub Enterprise, set {API_ENV} to its API URL (usually https://{real or repo.host}/api/v3) "
        f"and {ENTERPRISE_TOKEN_VARS[0]} to a token for it"
    )
    if repo.ssh and not alias:
        message += f". If {repo.host} is an SSH host alias for github.com, set {API_ENV}={GITHUB_API}"
    raise GitHubError(message)


def ssh_hostname(alias: str) -> str | None:
    """Return the host name the SSH config maps `alias` to (`ssh -G`, which connects nowhere), or None."""
    try:
        proc = subprocess.run(["ssh", "-G", "--", alias], capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname":
            return value.strip() or None
    return None


def api_host(api: str) -> str:
    """Return the host name of an API base URL (`api.github.com` for github.com's)."""
    return (urlsplit(api).hostname or "").lower()


def find_token(api: str) -> Token | None:
    """Return the token for the API at `api`, from the variables for its host, else `gh auth token`, else None.

    `GH_TOKEN` / `GITHUB_TOKEN` are for `api.github.com` only; any other host takes `GH_ENTERPRISE_TOKEN` /
    `GITHUB_ENTERPRISE_TOKEN`, so a github.com token never goes elsewhere.
    """
    host = api_host(api)
    github = host == "api.github.com"
    for var in GITHUB_TOKEN_VARS if github else ENTERPRISE_TOKEN_VARS:
        if os.environ.get(var):
            return Token(os.environ[var], var)
    gh_host = "github.com" if github else host
    token = gh_token(gh_host)
    return Token(token, f"`gh auth token --hostname {gh_host}`") if token else None


def token_hint(api: str) -> str:
    """Say how to provide a token for the API at `api`."""
    host = api_host(api)
    if host == "api.github.com":
        return "set GH_TOKEN or GITHUB_TOKEN, or log in with `gh auth login`"
    return f"set {ENTERPRISE_TOKEN_VARS[0]}, or log in with `gh auth login --hostname {host}`"


def gh_token(host: str) -> str | None:
    """Return `gh auth token` for `host`, or None if `gh` is missing or has none."""
    try:
        proc = subprocess.run(
            ["gh", "auth", "token", "--hostname", host], capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = proc.stdout.strip()
    return token if proc.returncode == 0 and token else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Turns every redirect into an `HTTPError`: following one would carry the token to another URL."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def set_status(repo: Repo, api: str, token: Token, sha: str, *, state: str, context: str, description: str) -> None:
    """Set one commit status on `sha` through the API at `api`, raising `GitHubError` with an explanation on failure.

    A redirect isn't followed, and fails.
    """
    body = {"state": state, "context": context, "description": description[:MAX_DESCRIPTION]}
    request = urllib.request.Request(
        f"{api}/repos/{repo.owner}/{repo.name}/statuses/{sha}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token.value}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "pytest-hwi",
        },
    )
    try:
        with _OPENER.open(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as e:
        raise GitHubError(_explain(e, repo, token, sha)) from None
    except urllib.error.URLError as e:
        raise GitHubError(f"couldn't reach {api}: {e.reason}") from None


def _explain(error: urllib.error.HTTPError, repo: Repo, token: Token, sha: str) -> str:
    """Turn an HTTP error response into a message saying what to check."""
    try:
        payload: Any = json.loads(error.read() or b"null")
    except ValueError:
        payload = None
    message = payload.get("message") if isinstance(payload, dict) else None
    detail = f"HTTP {error.code}" + (f": {message}" if message else "")
    slug = f"{repo.owner}/{repo.name}"
    if 300 <= error.code < 400:
        location = error.headers.get("Location") or "another URL"
        return (
            f"{detail}. The API redirected to {location}; hwi publish doesn't follow redirects, so the token "
            f"stays with the API it's for. Check {API_ENV}, or set it to the API's real URL"
        )
    if error.code == 401:
        return f"{detail}. The token (from {token.source}) was rejected"
    if error.code in (403, 404):
        return f"{detail}. Check that {slug} exists and the token can write commit statuses to it"
    if error.code == 422:
        return f"{detail}. Is commit {sha[:12]} pushed to {slug}?"
    return detail
