"""Filesystem discovery and local module resolution."""

from __future__ import annotations

import ast
import codecs
from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from .errors import ProjectNotFoundError, SourceReadError, SourceSyntaxError
from .docker_import_roots import docker_import_roots
from .models import ModuleInfo

IGNORED_DIRECTORIES = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "venv",
    "env",
    "node_modules",
}


@dataclass(frozen=True, slots=True)
class ModuleResolution:
    status: str
    module: str | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _ImportRoot:
    path: Path
    prefix: str = ""
    preferred: bool = False
    contextual: bool = False
    docker_only: bool = False
    applicability: tuple[Path, ...] = ()
    fallback: bool = False


class ProjectIndex:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ProjectNotFoundError(f"Project directory does not exist: {self.root}")
        self.modules: list[ModuleInfo] = []
        self.by_module: dict[str, ModuleInfo] = {}
        self.by_module_candidates: dict[str, tuple[ModuleInfo, ...]] = {}
        self.shadowed_modules: list[tuple[str, ModuleInfo, ModuleInfo]] = []
        self.import_candidates: dict[str, tuple[ModuleInfo, ...]] = {}
        self._candidate_roots: dict[tuple[str, int], _ImportRoot] = {}
        self.import_roots: tuple[_ImportRoot, ...] = ()

    @staticmethod
    def _sort_key(path: Path) -> tuple[object, ...]:
        """Stable source order, with conventional entry modules first."""
        relative_parts = path.parts
        stem = path.stem
        conventional = {"main": 0, "models": 1, "interface": 2}
        same_as_package = bool(path.parent.name and stem == path.parent.name)
        return (
            len(relative_parts),
            conventional.get(stem, 3),
            0 if same_as_package else 1,
            tuple(part.casefold() for part in relative_parts),
        )

    def discover(self) -> list[ModuleInfo]:
        paths = [
            path
            for path in self.root.rglob("*.py")
            if not any(
                part in IGNORED_DIRECTORIES or (part.startswith(".") and part != ".")
                for part in path.relative_to(self.root).parts[:-1]
            )
        ]
        paths.sort(key=lambda item: self._sort_key(item.relative_to(self.root)))
        self.modules = [self._parse(path) for path in paths]
        grouped: dict[str, list[ModuleInfo]] = {}
        for module in self.modules:
            grouped.setdefault(module.module, []).append(module)
        self.by_module_candidates = {
            name: tuple(sorted(items, key=self._module_preference))
            for name, items in grouped.items()
        }
        self.by_module = {name: items[0] for name, items in self.by_module_candidates.items()}
        self.shadowed_modules = [
            (name, shadowed, items[0])
            for name, items in sorted(self.by_module_candidates.items())
            for shadowed in items[1:]
        ]
        self._build_import_index()
        return self.modules

    def _build_import_index(self) -> None:
        roots = [_ImportRoot(Path("."))]
        roots.extend(self._setuptools_roots())
        roots.extend(self._ci_roots())
        roots.extend(
            _ImportRoot(
                hint.path, contextual=True, docker_only=True,
                applicability=hint.applicability,
            )
            for hint in docker_import_roots(self.root)
        )
        roots.extend(self._flat_src_fallback_roots())
        unique: dict[tuple[str, str], _ImportRoot] = {}
        for root in roots:
            key = (root.path.as_posix(), root.prefix)
            previous = unique.get(key)
            unique[key] = _ImportRoot(
                root.path, root.prefix,
                root.preferred or bool(previous and previous.preferred),
                root.contextual or bool(previous and previous.contextual),
                root.docker_only and (previous is None or previous.docker_only),
                tuple(dict.fromkeys([
                    *(previous.applicability if previous else ()), *root.applicability,
                ])) if root.docker_only and (previous is None or previous.docker_only) else (),
                root.fallback and (previous is None or previous.fallback),
            )
        self.import_roots = tuple(unique.values())
        grouped: dict[str, list[tuple[ModuleInfo, _ImportRoot]]] = {}
        for root in self.import_roots:
            absolute_root = self.root / root.path
            for module in self.modules:
                try:
                    relative = module.file.relative_to(absolute_root)
                except ValueError:
                    continue
                if root.fallback and not self._is_safe_fallback_module(relative):
                    continue
                parts = list(relative.with_suffix("").parts)
                if parts[-1] == "__init__":
                    parts.pop()
                name = ".".join(filter(None, [root.prefix, *parts]))
                if name:
                    grouped.setdefault(name, []).append((module, root))
        for name, entries in grouped.items():
            # Collapse a package/module collision inside one import root using
            # Python's regular-package precedence.  Do not collapse collisions
            # between roots: without an explicit ordering they are ambiguous.
            per_root: dict[tuple[str, str], list[tuple[ModuleInfo, _ImportRoot]]] = {}
            for entry in entries:
                key = (entry[1].path.as_posix(), entry[1].prefix)
                per_root.setdefault(key, []).append(entry)
            selected = [
                sorted(items, key=lambda item: self._module_preference(item[0]))[0]
                for items in per_root.values()
            ]
            selected.sort(key=lambda item: item[0].relative_path.as_posix())
            self.import_candidates[name] = tuple(item[0] for item in selected)
            for module, root in selected:
                self._candidate_roots[(name, id(module))] = root

    def _flat_src_fallback_roots(self) -> list[_ImportRoot]:
        src = self.root / "src"
        if not (src / "main.py").is_file() or (src / "__init__.py").is_file():
            return []
        return [_ImportRoot(Path("src"), fallback=True)]

    def _is_safe_fallback_module(self, relative: Path) -> bool:
        """Expose flat modules and children of regular, physically present packages."""
        if len(relative.parts) == 1:
            return True
        package_parts = relative.parts[:-1]
        return all(
            (self.root / "src" / Path(*package_parts[:depth]) / "__init__.py").is_file()
            for depth in range(1, len(package_parts) + 1)
        )

    def _setuptools_roots(self) -> list[_ImportRoot]:
        path = self.root / "pyproject.toml"
        if not path.is_file():
            return []
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            return []
        tool = data.get("tool", {})
        if not isinstance(tool, dict):
            return []
        setuptools = tool.get("setuptools", {})
        package_dir = setuptools.get("package-dir", {}) if isinstance(setuptools, dict) else {}
        if not isinstance(package_dir, dict):
            return []
        result = []
        for prefix, directory in package_dir.items():
            if not isinstance(prefix, str) or not isinstance(directory, str):
                continue
            relative = Path(directory)
            if relative.is_absolute() or ".." in relative.parts or not (self.root / relative).is_dir():
                continue
            result.append(_ImportRoot(relative, prefix.strip("."), preferred=True))
        return result

    def _ci_roots(self) -> list[_ImportRoot]:
        workflows = self.root / ".github" / "workflows"
        if not workflows.is_dir():
            return []
        result: list[_ImportRoot] = []
        for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            block_indent: int | None = None
            for line_index, line in enumerate(lines):
                indent = len(line) - len(line.lstrip())
                if block_indent is not None:
                    if not line.strip() or indent > block_indent:
                        continue
                    block_indent = None
                block_match = re.fullmatch(
                    r"(\s*)(-\s*)?[^:#]+:\s*[|>]"
                    r"(?:[1-9][+-]?|[+-][1-9]?)?\s*(?:#.*)?",
                    line,
                )
                if block_match:
                    block_indent = len(block_match.group(1)) + len(block_match.group(2) or "")
                    continue
                match = re.fullmatch(
                    r"\s*(?:-\s*)?run:\s*['\"]?([^'\"]+)['\"]?\s*", line,
                )
                if not match:
                    continue
                command = match.group(1).strip()
                if any(token in command for token in (";", "&&", "||", "|", "$", "`", "<", ">")):
                    continue
                words = command.split()
                script: str | None = None
                if len(words) == 2 and re.fullmatch(r"python(?:3(?:\.\d+)?)?", words[0]):
                    script = words[1]
                elif words and words[0] == "pyinstaller":
                    positional = [word for word in words[1:] if not word.startswith("-")]
                    if len(positional) == 1:
                        script = positional[0]
                if not script or not script.endswith(".py"):
                    continue
                working_directory = Path(".")
                for following in lines[line_index + 1:]:
                    following_indent = len(following) - len(following.lstrip())
                    directory_match = re.fullmatch(
                        r"\s*working-directory:\s*['\"]?([^'\"]+)['\"]?\s*",
                        following,
                    )
                    if directory_match:
                        working_directory = Path(directory_match.group(1).strip())
                        break
                    if following.strip() and following_indent <= indent:
                        break
                if (working_directory.is_absolute() or ".." in working_directory.parts
                        or not (self.root / working_directory).is_dir()):
                    continue
                relative = working_directory / script
                if relative.is_absolute() or ".." in relative.parts or not (self.root / relative).is_file():
                    continue
                result.append(_ImportRoot(relative.parent, contextual=True))
        return result

    @staticmethod
    def _module_preference(module: ModuleInfo) -> tuple[int, str]:
        # Python chooses a regular package over a same-directory module.
        is_package = module.relative_path.name == "__init__.py"
        return (0 if is_package else 1, module.relative_path.as_posix())

    def _parse(self, path: Path) -> ModuleInfo:
        relative = path.relative_to(self.root)
        module_parts = list(relative.with_suffix("").parts)
        if module_parts[-1] == "__init__":
            module_parts.pop()
        module_name = ".".join(module_parts)
        package = ".".join(relative.parent.parts) if relative.parent != Path(".") else ""
        try:
            source_bytes = path.read_bytes()
            source = source_bytes.decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise SourceReadError(f"Cannot read {path}: {exc}") from exc
        try:
            tree = ast.parse(source, filename=str(path), type_comments=True)
        except SyntaxError as exc:
            raise SourceSyntaxError(path, exc.msg, exc.lineno, exc.offset) from exc
        return ModuleInfo(
            name=path.stem,
            module=module_name,
            package=package,
            relative_path=relative,
            file=path,
            tree=tree,
            source=source,
            source_bytes=source_bytes,
            byte_order_mark_size=(
                len(codecs.BOM_UTF8) if source_bytes.startswith(codecs.BOM_UTF8) else 0
            ),
        )

    def resolve_module(
        self, requested: str, current_package: str = "", level: int = 0,
        current_path: Path | None = None,
    ) -> str | None:
        return self.resolve_module_result(
            requested, current_package, level, current_path,
        ).module

    def resolve_module_result(
        self, requested: str, current_package: str = "", level: int = 0,
        current_path: Path | None = None,
        _allow_fallback: bool | None = None,
    ) -> ModuleResolution:
        if _allow_fallback is None:
            _allow_fallback = level == 0
        if level:
            package_parts = current_package.split(".") if current_package else []
            keep = max(0, len(package_parts) - level + 1)
            requested = ".".join(package_parts[:keep] + ([requested] if requested else []))
        candidates = tuple(
            candidate for candidate in self.import_candidates.get(requested, ())
            if (
                not self._candidate_roots[(requested, id(candidate))].docker_only
                or self._root_applies(self._candidate_roots[(requested, id(candidate))], current_path)
            ) and (
                not self._candidate_roots[(requested, id(candidate))].fallback
                or (
                    _allow_fallback
                    and current_path is not None
                    and current_path.is_relative_to(
                        self._candidate_roots[(requested, id(candidate))].path
                    )
                )
            )
        )
        if candidates:
            parent_name = requested.rpartition(".")[0]
            if parent_name:
                parent = self.resolve_module_result(
                    parent_name, current_path=current_path,
                    _allow_fallback=_allow_fallback,
                )
                if parent.status == "conflict":
                    return ModuleResolution(
                        "conflict", candidates=tuple(module.module for module in candidates),
                    )
                if parent.status == "exact":
                    parent_module = self.by_module.get(parent.module or "")
                    if parent_module is None or parent_module.relative_path.name != "__init__.py":
                        return ModuleResolution("missing")
                    parent_roots = {
                        root
                        for candidate in self.import_candidates.get(parent_name, ())
                        if candidate.module == parent.module
                        for root in [self._candidate_roots[(parent_name, id(candidate))]]
                    }
                    candidates = tuple(
                        candidate for candidate in candidates
                        if self._candidate_roots[(requested, id(candidate))] in parent_roots
                    )
                    if not candidates:
                        return ModuleResolution("missing")
            preferred = [
                module for module in candidates
                if self._candidate_roots[(requested, id(module))].preferred
                or (
                    self._candidate_roots[(requested, id(module))].contextual
                    and self._root_applies(
                        self._candidate_roots[(requested, id(module))], current_path,
                    )
                )
            ]
            effective = preferred or list(candidates)
            if len(effective) == 1:
                return ModuleResolution("exact", effective[0].module)
            return ModuleResolution(
                "conflict", candidates=tuple(module.module for module in effective),
            )
        if level:
            return ModuleResolution("missing")
        # The test project uses its repository-qualified import path while the
        # selected analysis root starts deeper.  Accept only that explicit form,
        # not an arbitrary qualified name which happens to share a suffix.
        candidates = [
            name
            for name in self.by_module
            if requested.endswith(f".{self.root.name}.{name}")
        ]
        match = max(candidates, key=lambda item: len(item.split(".")), default=None)
        return ModuleResolution("exact", match) if match else ModuleResolution("missing")

    @staticmethod
    def _root_applies(root: _ImportRoot, current_path: Path | None) -> bool:
        if current_path is None:
            return False
        scopes = root.applicability or (root.path,)
        return any(current_path.is_relative_to(scope) for scope in scopes)
