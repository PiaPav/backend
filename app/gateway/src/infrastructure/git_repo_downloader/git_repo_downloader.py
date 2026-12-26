"""Asynchronous importer for public GitHub/GitLab repository snapshots."""

import asyncio
import tempfile
from pathlib import Path

import httpx

from ._archive import _download_archive, _unpack_archive
from ._archive import _download_archive_bytes
from ._providers import _get_commit_sha, _parse_repo


async def download_git_repo(url: str, branch: str, path: str | Path) -> str:
    """Download a public repository branch snapshot into a NEW directory.

    Returns the commit SHA that was downloaded.
    Raises ValueError for unsupported URLs, unsafe archives and invalid parameters;
    httpx.HTTPStatusError for HTTP errors; httpx.RequestError for network errors.
    """
    host, repo = _parse_repo(url)
    if not isinstance(branch, str) or not branch.strip():
        raise ValueError("Branch must be a non-empty string")
    if not isinstance(path, (str, Path)) or not str(path):
        raise ValueError("Path must be a non-empty filesystem path")

    destination = Path(path).expanduser().absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Destination already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)

    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        sha = await _get_commit_sha(client, host, repo, branch)
        with tempfile.TemporaryDirectory(prefix="git-repo-", dir=destination.parent) as temp:
            temp_dir = Path(temp)
            archive_path = temp_dir / "archive.zip"
            extracted_path = temp_dir / "extracted"
            await _download_archive(client, host, repo, sha, archive_path)
            await asyncio.to_thread(_unpack_archive, archive_path, extracted_path)
            # Publish only a fully extracted snapshot, never a partial directory.
            if destination.exists() or destination.is_symlink():
                raise FileExistsError(f"Destination already exists: {destination}")
            extracted_path.rename(destination)
    return sha


async def download_git_repo_bytes(url: str,  branch: str) -> bytes:
    host, repo = _parse_repo(url)

    if not isinstance(branch, str) or not branch.strip():
        raise ValueError("Branch must be a non-empty string")

    timeout = httpx.Timeout(30.0, connect=10.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        sha = await _get_commit_sha(client, host, repo, branch)

        return await _download_archive_bytes(client=client, host=host, repo=repo, sha=sha)
