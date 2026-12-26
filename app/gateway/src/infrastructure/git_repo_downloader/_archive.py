"""Private bounded, safe ZIP archive extraction."""

import stat
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

import aiofiles
import httpx

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 500 * 1024 * 1024
MAX_FILES = 20_000
_CHUNK_SIZE = 1024 * 1024


async def _download_archive(
        client: httpx.AsyncClient, host: str, repo: str, sha: str, archive_path: Path
) -> None:
    if host == "github.com":
        url = f"https://api.github.com/repos/{repo}/zipball/{sha}"
    else:
        url = f"https://gitlab.com/api/v4/projects/{quote(repo, safe='')}/repository/archive.zip?sha={sha}"

    # Redirects are handled explicitly to avoid fetching arbitrary URLs.
    for _ in range(5):
        async with client.stream("GET", url) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("Archive redirect is missing Location")
                next_url = str(response.url.join(location))
                target = urlsplit(next_url)
                allowed = {"api.github.com", "codeload.github.com"} if host == "github.com" else {"gitlab.com"}
                if target.scheme != "https" or target.hostname not in allowed or target.port or target.username or target.password:
                    raise ValueError("Archive redirect points to an untrusted host")
                url = next_url
                continue

            response.raise_for_status()
            total = 0
            async with aiofiles.open(archive_path, "wb") as output:
                async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                    total += len(chunk)
                    if total > MAX_ARCHIVE_BYTES:
                        raise ValueError("Repository archive exceeds the 100 MB download limit")
                    await output.write(chunk)
            return

    raise ValueError("Too many archive redirects")


def _unpack_archive(archive_path: Path, destination: Path) -> None:
    """Extract files without the provider-generated top-level folder."""
    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
        file_count = 0
        unpacked_bytes = 0
        root_name = None

        for info in infos:
            name = info.filename
            if "\\" in name or name.startswith("/"):
                raise ValueError("Unsafe path in repository archive")
            parts = PurePosixPath(name).parts
            if not parts or any(part in {".", ".."} for part in name.split("/")):
                raise ValueError("Unsafe path in repository archive")
            if root_name is None:
                root_name = parts[0]
            if parts[0] != root_name:
                raise ValueError("Unexpected archive structure")

            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}):
                raise ValueError("Links and special files are not supported")

            if not info.is_dir():
                file_count += 1
                unpacked_bytes += info.file_size
                if file_count > MAX_FILES or unpacked_bytes > MAX_UNPACKED_BYTES:
                    raise ValueError("Repository archive exceeds extraction limits")

        destination.mkdir()
        actual_total = 0
        for info in infos:
            parts = PurePosixPath(info.filename).parts
            if len(parts) < 2:
                continue  # Ignore the provider-generated root directory.
            target = destination.joinpath(*parts[1:])
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                while chunk := source.read(_CHUNK_SIZE):
                    actual_total += len(chunk)
                    if actual_total > MAX_UNPACKED_BYTES:
                        raise ValueError("Repository archive exceeds extraction limits")
                    output.write(chunk)


async def _download_archive_bytes(
        client: httpx.AsyncClient,
        host: str,
        repo: str,
        sha: str,
) -> bytes:
    if host == "github.com":
        url = f"https://api.github.com/repos/{repo}/zipball/{sha}"
        allowed_hosts = {"api.github.com", "codeload.github.com"}
    else:
        url = (
            "https://gitlab.com/api/v4/projects/"
            f"{quote(repo, safe='')}/repository/archive.zip?sha={sha}"
        )
        allowed_hosts = {"gitlab.com"}

    for _ in range(5):
        async with client.stream("GET", url) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("Missing redirect location")

                url = str(response.url.join(location))
                target = urlsplit(url)

                if (
                        target.scheme != "https"
                        or target.hostname not in allowed_hosts
                        or target.port is not None
                        or target.username is not None
                        or target.password is not None
                ):
                    raise ValueError("Untrusted redirect")
                continue

            response.raise_for_status()

            archive = bytearray()

            async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                if len(archive) + len(chunk) > MAX_ARCHIVE_BYTES:
                    raise ValueError("Archive exceeds 100 MB")
                archive.extend(chunk)

            return bytes(archive)

    raise ValueError("Too many redirects")
