"""Conservative import-root hints from a small, literal Dockerfile subset."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re


_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_VARIABLE_OR_GLOB = re.compile(r"[$*?\[\]{}]")
_PARSER_DIRECTIVE = re.compile(r"^#\s*(?:syntax|escape)\s*=", re.IGNORECASE)
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True, slots=True)
class DockerImportRoot:
    path: Path
    applicability: tuple[Path, ...]


def docker_import_roots(project: Path) -> list[DockerImportRoot]:
    """Return contextual roots only for a completely supported root Dockerfile.

    The accepted subset is deliberately small: one leading FROM, literal
    directory COPY, optional literal ENV PYTHONPATH and WORKDIR, and one
    two-item JSON CMD. Any other instruction (including ADD, RUN, ENTRYPOINT,
    and stages), parser directive, continuation, or Docker ignore file makes
    the whole hint unusable.
    """
    dockerfile = project / "Dockerfile"
    if (not dockerfile.is_file() or (project / ".dockerignore").exists()
            or (project / "Dockerfile.dockerignore").exists()):
        return []
    try:
        lines = dockerfile.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    if any(_PARSER_DIRECTIVE.match(line.lstrip()) for line in lines):
        return []
    if any(line.rstrip().endswith("\\") for line in lines):
        return []

    copies: list[tuple[Path, PurePosixPath]] = []
    python_paths: list[PurePosixPath] | None = None
    workdir: PurePosixPath | None = None
    command: list[object] | None = None
    from_count = 0
    instruction_count = 0

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        instruction, separator, argument = line.partition(" ")
        if not separator:
            return []
        instruction = instruction.upper()
        argument = argument.strip()
        instruction_count += 1
        if instruction == "FROM":
            from_count += 1
            if (instruction_count != 1 or from_count != 1
                    or len(argument.split()) != 1 or _unsafe(argument)):
                return []
        elif instruction == "COPY":
            parsed = _copy(argument, project)
            if parsed is None:
                return []
            source, destination = parsed
            if any(_overlaps(source, old_source) or _posix_overlaps(destination, old_destination)
                   for old_source, old_destination in copies):
                return []
            copies.append(parsed)
        elif instruction == "ENV":
            if python_paths is not None:
                return []
            value = None
            if argument.startswith("PYTHONPATH="):
                value = argument.removeprefix("PYTHONPATH=")
            elif argument.startswith("PYTHONPATH "):
                value = argument.removeprefix("PYTHONPATH ").strip()
            if value is None or not value or any(not part for part in value.split(":")):
                return []
            python_paths = [_absolute_posix(part) for part in value.split(":")]
            if any(path is None for path in python_paths):
                return []
        elif instruction == "WORKDIR":
            if workdir is not None:
                return []
            workdir = _absolute_posix(argument)
            if workdir is None:
                return []
        elif instruction == "CMD":
            if command is not None:
                return []
            try:
                command = json.loads(argument)
            except (ValueError, RecursionError, UnicodeError):
                return []
            if (not isinstance(command, list) or len(command) != 2
                    or not all(isinstance(item, str) for item in command)
                    or not _PYTHON.fullmatch(command[0])):
                return []
        else:
            return []

    if from_count != 1 or command is None or not copies:
        return []
    script_text = command[1]
    if _unsafe(script_text) or not script_text.endswith(".py"):
        return []
    script = PurePosixPath(script_text)
    if not script.is_absolute():
        if workdir is None or ".." in script.parts:
            return []
        script = workdir / script
    script_source = _map_container_path(script, copies)
    if script_source is None or not _safe_file(project, script_source):
        return []

    script_scope = _mapped_source_root(script, copies)
    if script_scope is None:
        return []
    if python_paths is None:
        return ([DockerImportRoot(script_source.parent, (script_scope,))]
                if _safe_directory(project, script_source.parent) else [])

    mapped_python_paths: list[tuple[Path, Path]] = []
    for container_root in python_paths:
        source_root = _map_container_path(container_root, copies)
        source_scope = _mapped_source_root(container_root, copies)
        if source_root is None or source_scope is None or not _safe_directory(project, source_root):
            return []
        mapped_python_paths.append((source_root, source_scope))
    applicability = tuple(dict.fromkeys([script_scope, *(scope for _, scope in mapped_python_paths)]))
    roots = [script_source.parent, *(root for root, _ in mapped_python_paths)]
    return [DockerImportRoot(root, applicability) for root in dict.fromkeys(roots)]


def _copy(argument: str, project: Path) -> tuple[Path, PurePosixPath] | None:
    if argument.startswith("["):
        try:
            values = json.loads(argument)
        except (ValueError, RecursionError, UnicodeError):
            return None
        if not isinstance(values, list) or len(values) != 2 or not all(isinstance(v, str) for v in values):
            return None
        source_text, destination_text = values
    else:
        values = argument.split()
        if len(values) != 2:
            return None
        source_text, destination_text = values
    if _unsafe(source_text) or _unsafe(destination_text):
        return None
    source = Path(source_text)
    destination = _absolute_posix(destination_text)
    if source.is_absolute() or ".." in source.parts or destination is None:
        return None
    absolute = project / source
    try:
        resolved = absolute.resolve(strict=True)
        resolved.relative_to(project.resolve())
    except (OSError, ValueError):
        return None
    if not resolved.is_dir() or resolved != absolute.absolute() or _contains_symlink(absolute):
        return None
    return source, destination


def _absolute_posix(value: str) -> PurePosixPath | None:
    if _unsafe(value):
        return None
    path = PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts:
        return None
    return path


def _unsafe(value: str) -> bool:
    return (
        not value
        or bool(_VARIABLE_OR_GLOB.search(value))
        or bool(_WINDOWS_DRIVE.match(value))
        or "\\" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _contains_symlink(directory: Path) -> bool:
    try:
        return directory.is_symlink() or any(path.is_symlink() for path in directory.rglob("*"))
    except OSError:
        return True


def _safe_file(project: Path, relative: Path) -> bool:
    return _safe_path(project, relative, directory=False)


def _safe_directory(project: Path, relative: Path) -> bool:
    return _safe_path(project, relative, directory=True)


def _safe_path(project: Path, relative: Path, *, directory: bool) -> bool:
    path = project / relative
    try:
        path.resolve(strict=True).relative_to(project.resolve())
    except (OSError, ValueError):
        return False
    return path.is_dir() if directory else path.is_file()


def _map_container_path(path: PurePosixPath, copies: list[tuple[Path, PurePosixPath]]) -> Path | None:
    matches: list[Path] = []
    for source, destination in copies:
        try:
            relative = path.relative_to(destination)
        except ValueError:
            continue
        matches.append(source / Path(*relative.parts))
    return matches[0] if len(matches) == 1 else None


def _mapped_source_root(
    path: PurePosixPath, copies: list[tuple[Path, PurePosixPath]],
) -> Path | None:
    matches = [source for source, destination in copies if path.is_relative_to(destination)]
    return matches[0] if len(matches) == 1 else None


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _overlaps(left: Path, right: Path) -> bool:
    return _is_within(left, right) or _is_within(right, left)


def _posix_overlaps(left: PurePosixPath, right: PurePosixPath) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)
