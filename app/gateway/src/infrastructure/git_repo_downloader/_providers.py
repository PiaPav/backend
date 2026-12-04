"""Private GitHub/GitLab API helpers."""

import re
from urllib.parse import quote, urlsplit

import httpx

_SHA_PATTERN = re.compile(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}")

def _parse_repo(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password or parts.port:
        raise ValueError("Repository URL must be a public HTTPS URL without credentials or port")
    if parts.query or parts.fragment:
        raise ValueError("Repository URL must not contain a query or fragment")

    host = (parts.hostname or "").lower()
    if host not in {"github.com", "gitlab.com"}:
        raise ValueError("Only github.com and gitlab.com are supported")

    repo = parts.path.strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    segments = repo.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise ValueError("Invalid repository path")
    if host == "github.com" and len(segments) != 2:
        raise ValueError("GitHub URL must be https://github.com/owner/repo")
    if host == "gitlab.com" and len(segments) < 2:
        raise ValueError("GitLab URL must be https://gitlab.com/group/repo")
    return host, repo


async def _get_commit_sha(client: httpx.AsyncClient, host: str, repo: str, branch: str) -> str:
    if host == "github.com":
        owner, name = repo.split("/")
        endpoint = f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(name, safe='')}/branches/{quote(branch, safe='')}"
        response = await client.get(endpoint)
        response.raise_for_status()
        sha = response.json()["commit"]["sha"]
    else:
        project = quote(repo, safe="")
        endpoint = f"https://gitlab.com/api/v4/projects/{project}/repository/branches/{quote(branch, safe='')}"
        response = await client.get(endpoint)
        response.raise_for_status()
        sha = response.json()["commit"]["id"]

    if not isinstance(sha, str) or _SHA_PATTERN.fullmatch(sha) is None:
        raise ValueError("Provider returned an invalid commit SHA")
    return sha


