# git-repo-downloader

Small asynchronous Python 3.13+ package to download the files in the latest commit of a specified branch of a public GitHub or GitLab repository. No `.git` history is downloaded.

## Install

```bash
pip install .
```

## Usage

```python
import asyncio
from git_repo_downloader import download_git_repo

async def main():
    sha = await download_git_repo(
        url="https://github.com/psf/requests",
        branch="main",
        path="./downloads/requests",
    )
    print("Downloaded commit:", sha)

asyncio.run(main())
```

Use `await download_git_repo(...)` directly from an async backend endpoint. The returned SHA identifies the exact snapshot. GitLab nested group paths are supported.

**Destination must not exist.** On failure, no partial destination directory remains. To refresh, download to a different directory and swap it into place at your application layer.

## Limitations

- Public repositories on `github.com` and `gitlab.com` only (no authentication or self-hosted instances).
- Up to 100 MiB compressed, 500 MiB extracted, 20,000 files per import. Limits are constants in `_archive.py`.
- ZIP symlinks and special files are rejected; Git submodule contents and Git LFS blobs may not be included as regular files.
- The service doesn't execute downloaded files.
- Errors are propagated to the caller (`ValueError`, `FileExistsError`, `httpx.HTTPError`, `zipfile.BadZipFile`, and filesystem errors).

Uses the GitHub/GitLab branches APIs to resolve the branch HEAD SHA and downloads an archive for that immutable SHA. Archive extraction is offloaded to a thread to avoid blocking the event loop.

## Flat project structure

```text
git_repo_downloader/
├── __init__.py
├── git_repo_downloader.py  # only public function
├── _providers.py          # GitHub/GitLab URL and API logic
├── _archive.py            # ZIP download and safe extraction
├── pyproject.toml
└── README.md
```

All three Python modules are installed at the top level. There is no nested package directory.
