"""Conservative import-root hints from literal GitHub Actions steps."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import re


_KEY = re.compile(r"([A-Za-z][A-Za-z0-9_-]*):(?:\s*(.*))?")
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?")
_UNSAFE_COMMAND = re.compile(r"[;&|$`<>\\]")
_UNSAFE_YAML = re.compile(r"(?:^|\s)(?:&[A-Za-z0-9_-]+|\*[A-Za-z0-9_-]+)(?:\s|$)")
_DEFAULTS_KEY = re.compile(r"\s*(?:defaults|'defaults'|\"defaults\")\s*:")
_PYINSTALLER_VALUELESS_OPTIONS = {"--onefile"}


def workflow_import_roots(project: Path, workflow: Path) -> list[Path]:
    """Return roots proved by a deliberately small workflow syntax subset.

    Workflow/job ``defaults`` and YAML anchors or merges disable all hints from
    the file. Only direct keys of list items below ``steps`` are considered.
    """
    try:
        lines = workflow.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    structural = _structural_lines(lines)
    if any(
        _DEFAULTS_KEY.match(line)
        or re.match(r"\s*<<\s*:", line)
        or _UNSAFE_YAML.search(line)
        for _, line in structural
    ):
        return []

    result: list[Path] = []
    for index in _steps_indices(structural):
        line = lines[index]
        match = re.fullmatch(r"(\s*)steps:\s*(?:#.*)?", line)
        assert match is not None
        steps_indent = len(match.group(1))
        end = index + 1
        while end < len(lines):
            if lines[end].strip() and _indent(lines[end]) <= steps_indent:
                break
            end += 1
        result.extend(_steps_roots(project, lines[index + 1:end], steps_indent))
    return result


def _structural_lines(lines: list[str]) -> list[tuple[int, str]]:
    result: list[tuple[int, str]] = []
    block_indent: int | None = None
    for index, line in enumerate(lines):
        if block_indent is not None:
            if not line.strip() or _indent(line) > block_indent:
                continue
            block_indent = None
        result.append((index, line))
        match = re.fullmatch(r"(\s*)(?:-\s*)?[^:#]+:\s*[|>]"
                             r"(?:[1-9][+-]?|[+-][1-9]?)?\s*(?:#.*)?", line)
        if match:
            block_indent = len(match.group(1)) + (2 if line.lstrip().startswith("-") else 0)
    return result


def _steps_indices(structural: list[tuple[int, str]]) -> list[int]:
    """Find legacy top-level steps and direct ``jobs.<job>.steps`` only."""
    result = [
        index for index, line in structural
        if _indent(line) == 0 and re.fullmatch(r"steps:\s*(?:#.*)?", line)
    ]
    for position, (_, line) in enumerate(structural):
        if _indent(line) != 0 or not re.fullmatch(r"jobs:\s*(?:#.*)?", line):
            continue
        end = position + 1
        while end < len(structural) and _indent(structural[end][1]) > 0:
            end += 1
        section = structural[position + 1:end]
        positive_indents = [_indent(raw) for _, raw in section if raw.strip()]
        if not positive_indents:
            continue
        job_indent = min(positive_indents)
        job_positions = [
            offset for offset, (_, raw) in enumerate(section)
            if _indent(raw) == job_indent and _container_key(raw)
        ]
        for job_position, job_start in enumerate(job_positions):
            job_end = job_positions[job_position + 1] if job_position + 1 < len(job_positions) else len(section)
            job_lines = section[job_start + 1:job_end]
            child_indents = [_indent(raw) for _, raw in job_lines if raw.strip() and _indent(raw) > job_indent]
            if not child_indents:
                continue
            child_indent = min(child_indents)
            result.extend(
                index for index, raw in job_lines
                if _indent(raw) == child_indent
                and re.fullmatch(r"\s*steps:\s*(?:#.*)?", raw)
            )
    return sorted(set(result))


def _container_key(line: str) -> bool:
    match = _KEY.fullmatch(line.strip())
    return bool(match and not (match.group(2) or "").strip())


def _steps_roots(project: Path, lines: list[str], steps_indent: int) -> list[Path]:
    starts = [
        index for index, line in enumerate(lines)
        if re.match(r"^\s*-\s+", line) and _indent(line) > steps_indent
    ]
    if not starts:
        return []
    item_indent = _indent(lines[starts[0]])
    starts = [index for index in starts if _indent(lines[index]) == item_indent]
    result: list[Path] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        root = _step_root(project, lines[start:end], item_indent)
        if root is not None:
            result.append(root)
    return result


def _step_root(project: Path, lines: list[str], item_indent: int) -> Path | None:
    first = lines[0].lstrip()[1:].lstrip()
    logical = [(item_indent + 2, first, 0)]
    logical.extend((_indent(line), line.strip(), index) for index, line in enumerate(lines[1:], 1))
    values: dict[str, str] = {}
    key_indent = item_indent + 2
    position = 0
    while position < len(logical):
        indent, text, source_index = logical[position]
        position += 1
        if not text or text.startswith("#") or indent != key_indent:
            continue
        match = _KEY.fullmatch(text)
        if not match:
            return None
        key, value = match.group(1), (match.group(2) or "").strip()
        if key in values:
            return None
        if key == "run" and value in {"|", "|-", ">-"}:
            content = []
            for raw in lines[source_index + 1:]:
                if raw.strip() and _indent(raw) <= key_indent:
                    break
                content.append(raw)
            value = _block_command(content, value)
            if value is None:
                return None
        values[key] = value
    if "run" not in values or "shell" in values or "uses" in values:
        return None
    command = _plain_scalar(values["run"])
    directory = _plain_scalar(values.get("working-directory", "."))
    if command is None or directory is None:
        return None
    script = _script(command)
    working_directory = _safe_path(directory)
    script_path = _safe_path(script) if script is not None else None
    if working_directory is None or script_path is None:
        return None
    relative = working_directory / script_path
    directory_path = project / working_directory
    file_path = project / relative
    try:
        project_physical = project.resolve(strict=True)
        directory_physical = directory_path.resolve(strict=True)
        file_physical = file_path.resolve(strict=True)
        directory_physical.relative_to(project_physical)
        file_physical.relative_to(project_physical)
    except (OSError, RuntimeError, ValueError):
        return None
    if (
        not directory_path.is_dir()
        or not file_path.is_file()
        or directory_physical != project_physical / working_directory
        or file_physical != project_physical / relative
    ):
        return None
    return relative.parent


def _block_command(lines: list[str], style: str) -> str | None:
    if not lines or any(not line.strip() for line in lines):
        return None
    indents = {_indent(line) for line in lines}
    if len(indents) != 1:
        return None
    content = [line.strip() for line in lines]
    if style in {"|", "|-"}:
        return content[0] if len(content) == 1 else None
    return " ".join(content)


def _plain_scalar(value: str) -> str | None:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    elif "'" in value or '"' in value:
        return None
    value = value.strip()
    return value if value and "#" not in value else None


def _script(command: str) -> str | None:
    if _UNSAFE_COMMAND.search(command):
        return None
    words = command.split()
    if len(words) == 2 and _PYTHON.fullmatch(words[0]):
        script = words[1]
    elif words and words[0] == "pyinstaller":
        if any(word.startswith("-") and word not in _PYINSTALLER_VALUELESS_OPTIONS for word in words[1:]):
            return None
        positional = [word for word in words[1:] if not word.startswith("-")]
        script = positional[0] if len(positional) == 1 else None
    else:
        script = None
    return script if script and script.endswith(".py") else None


def _safe_path(value: str | None) -> Path | None:
    if value is None or "\\" in value or re.match(r"^[A-Za-z]:", value):
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or any(part in {"", "."} for part in path.parts):
        return Path(".") if value == "." else None
    if any(re.search(r"[$*?\[\]{}]", part) for part in path.parts):
        return None
    return Path(*path.parts)


def _indent(line: str) -> int:
    prefix = line[:len(line) - len(line.lstrip())]
    return len(prefix) if "\t" not in prefix else -1
