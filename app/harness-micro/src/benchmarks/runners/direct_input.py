"""Strict preparation of producer artifacts for direct benchmark execution."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Mapping

from benchmarks.artifacts import StagedArtifactBundle, validate_staged_bundle
from benchmarks.runners.run_configuration import (ResolvedRunConfiguration,
    validate_effective_configuration, validate_required_profiles)
from core_server.models.task_models import HarnessInputData
from harness_service.harness_runner import HarnessRequest
from tools_engine.models.source_index_model import SourceIndex

DERIVED_SOURCE_INDEX_NAME = "source-index.json"

_SHA = re.compile(r"[0-9a-f]{64}")
_FILE_KEYS = {"relative_path", "name", "module", "sha256", "size_bytes", "encoding",
              "classes", "functions", "constants"}
_SYMBOL_KEYS = {"source_id", "kind", "name", "qualified_name", "file", "parent_id", "span",
                "methods", "fields"}
_SPAN_KEYS = {"start_line", "start_column", "end_line", "end_column", "start_byte", "end_byte"}
_KINDS = {"class", "method", "function", "field", "constant"}


def _link_like(path: Path) -> bool:
    junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(junction and junction()) or bool(
        getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _ordinary_directory(path: Path, name: str) -> Path:
    try:
        if _link_like(path) or not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"{name} must be an ordinary existing directory")
        resolved = path.resolve(strict=True)
        current = resolved
        while current != current.parent:
            if _link_like(current):
                raise ValueError(f"{name} contains a link-like component")
            current = current.parent
        return resolved
    except OSError as error:
        raise ValueError(f"cannot inspect {name}") from error


def _safe_string(value: object, context: str) -> str:
    if type(value) is not str or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{context} must be a safe string")
    return value


def _relative(value: object, context: str) -> str:
    if type(value) is not str:
        raise ValueError(f"{context} must be a string")
    posix, windows = PurePosixPath(value), PureWindowsPath(value)
    if (not value or "\\" in value or posix.is_absolute() or windows.is_absolute() or windows.drive
            or posix.as_posix() != value or any(part in {"", ".", ".."} for part in posix.parts)):
        raise ValueError(f"{context} must be an exact relative POSIX path")
    return value


def _source_file(root: Path, relative: str) -> Path:
    current = root
    for part in PurePosixPath(relative).parts:
        current /= part
        if _link_like(current):
            raise ValueError("source index references a link-like source entry")
    try:
        if not stat.S_ISREG(current.lstat().st_mode):
            raise ValueError("source index references a non-file")
        current.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, ValueError) as error:
        raise ValueError("source index reference escaped source root") from error
    return current


def _catalog(value: object, *, allowed: set[str], symbols: Mapping[str, object], context: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be an object")
    for name, references in value.items():
        _safe_string(name, f"{context} key")
        if not isinstance(references, list) or any(type(item) is not str for item in references):
            raise ValueError(f"{context} references must be string lists")
        for source_id in references:
            symbol = symbols.get(source_id)
            if not isinstance(symbol, dict) or symbol.get("kind") not in allowed:
                raise ValueError(f"{context} references an unknown or incompatible symbol")


def _expected_catalog(symbols: Mapping[str, object], kinds: set[str], *,
                      file: str | None = None, parent: str | None = None) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for source_id, value in symbols.items():
        symbol = value  # The complete symbol shape is validated before this helper is used.
        if (isinstance(symbol, dict) and symbol["kind"] in kinds
                and (file is None or symbol["file"] == file)
                and (parent is None or symbol["parent_id"] == parent)):
            result.setdefault(symbol["name"], []).append(source_id)
    return result


def _validate_index(raw: object, source_root: Path, project_fingerprint: str) -> dict[str, object]:
    if not isinstance(raw, dict) or set(raw) != {"schema_version", "project", "files_by_name", "files", "symbols", "lookup"}:
        raise ValueError("invalid staged source index shape")
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        raise ValueError("source index schema_version must be 1")
    project, files, by_name, symbols, lookup = (raw[k] for k in ("project", "files", "files_by_name", "symbols", "lookup"))
    if not isinstance(project, dict) or set(project) != {"root", "fingerprint", "file_count"}:
        raise ValueError("invalid source index project")
    _safe_string(project["root"], "project.root")
    if project["fingerprint"] != project_fingerprint or _SHA.fullmatch(str(project["fingerprint"])) is None:
        raise ValueError("source index project fingerprint mismatch")
    if not isinstance(files, dict) or type(project["file_count"]) is not int or project["file_count"] != len(files):
        raise ValueError("source index file_count mismatch")
    if not isinstance(by_name, dict) or not isinstance(symbols, dict) or not isinstance(lookup, dict) or set(lookup) != {"classes", "methods", "functions", "constants"}:
        raise ValueError("invalid source index catalogs")
    known: set[str] = set()
    for key, descriptor in files.items():
        relative = _relative(key, "files key")
        if not isinstance(descriptor, dict) or set(descriptor) != _FILE_KEYS or descriptor["relative_path"] != relative:
            raise ValueError("invalid source file shape")
        if descriptor["name"] != PurePosixPath(relative).name:
            raise ValueError("source file name mismatch")
        _safe_string(descriptor["module"], "source file module"); _safe_string(descriptor["encoding"], "source file encoding")
        expected_hash, expected_size = descriptor["sha256"], descriptor["size_bytes"]
        if type(expected_hash) is not str or _SHA.fullmatch(expected_hash) is None or type(expected_size) is not int or expected_size < 0:
            raise ValueError("invalid source file descriptor")
        content = _source_file(source_root, relative).read_bytes()
        if len(content) != expected_size or hashlib.sha256(content).hexdigest() != expected_hash:
            raise ValueError("staged source file does not match source index")
        known.add(relative)
    for source_id, symbol in symbols.items():
        _safe_string(source_id, "symbol key")
        if not isinstance(symbol, dict) or set(symbol) != _SYMBOL_KEYS or symbol["source_id"] != source_id:
            raise ValueError("invalid source symbol shape")
        if symbol["kind"] not in _KINDS or _relative(symbol["file"], "symbol file") not in known:
            raise ValueError("invalid source symbol identity")
        _safe_string(symbol["name"], "symbol name"); _safe_string(symbol["qualified_name"], "qualified name")
        if symbol["parent_id"] is not None and type(symbol["parent_id"]) is not str:
            raise ValueError("invalid symbol parent")
        span = symbol["span"]
        if not isinstance(span, dict) or set(span) != _SPAN_KEYS or any(type(span[k]) is not int or span[k] < 0 for k in _SPAN_KEYS):
            raise ValueError("invalid source span")
        if span["start_line"] < 1 or span["end_line"] < span["start_line"] or span["end_byte"] < span["start_byte"]:
            raise ValueError("contradictory source span")
    for source_id, symbol in symbols.items():
        parent = symbol["parent_id"]
        if parent is not None and parent not in symbols:
            raise ValueError("symbol references an unknown parent")
        if symbol["kind"] in {"method", "field"}:
            if parent is None or symbols[parent]["kind"] != "class":
                raise ValueError("class member must reference a class parent")
        elif parent is not None:
            raise ValueError("non-member symbol must not reference a parent")
        _catalog(symbol["methods"], allowed={"method"}, symbols=symbols, context="class methods")
        _catalog(symbol["fields"], allowed={"field"}, symbols=symbols, context="class fields")
        if symbol["kind"] != "class" and (symbol["methods"] or symbol["fields"]):
            raise ValueError("only classes may contain member catalogs")
        if symbol["kind"] == "class" and (
                symbol["methods"] != _expected_catalog(symbols, {"method"}, parent=source_id)
                or symbol["fields"] != _expected_catalog(symbols, {"field"}, parent=source_id)):
            raise ValueError("class member catalogs are inconsistent")
    for relative, descriptor in files.items():
        _catalog(descriptor["classes"], allowed={"class"}, symbols=symbols, context="file classes")
        _catalog(descriptor["functions"], allowed={"function"}, symbols=symbols, context="file functions")
        _catalog(descriptor["constants"], allowed={"constant"}, symbols=symbols, context="file constants")
        for catalog in (descriptor["classes"], descriptor["functions"], descriptor["constants"]):
            if any(symbols[item]["file"] != relative for refs in catalog.values() for item in refs):
                raise ValueError("file catalog references another file")
        if (descriptor["classes"] != _expected_catalog(symbols, {"class"}, file=relative)
                or descriptor["functions"] != _expected_catalog(symbols, {"function"}, file=relative)
                or descriptor["constants"] != _expected_catalog(symbols, {"constant"}, file=relative)):
            raise ValueError("source file catalogs are inconsistent")
    expected_by_name: dict[str, list[str]] = {}
    for relative in files:
        expected_by_name.setdefault(PurePosixPath(relative).name, []).append(relative)
    if by_name != expected_by_name:
        raise ValueError("files_by_name is inconsistent")
    for key, kinds in {"classes": {"class"}, "methods": {"method"}, "functions": {"function"}, "constants": {"constant"}}.items():
        _catalog(lookup[key], allowed=kinds, symbols=symbols, context=f"lookup.{key}")
        if lookup[key] != _expected_catalog(symbols, kinds):
            raise ValueError(f"lookup.{key} is inconsistent")
    try:
        SourceIndex.from_dict(raw)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("source index is incompatible with runtime model") from error
    return raw


def _load_index(bundle: StagedArtifactBundle) -> tuple[dict[str, object], str]:
    try:
        root = _ordinary_directory(bundle.root, "staged root")
        path = bundle.source_index.path
        relative = path.relative_to(bundle.root)
        current = bundle.root
        for part in relative.parts:
            current /= part
            if _link_like(current):
                raise ValueError("staged source index path must not contain link-like entries")
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("staged source index must be an ordinary file")
        path.resolve(strict=True).relative_to(root)
        encoded = path.read_bytes()
        if (len(encoded) != bundle.source_index.size_bytes
                or hashlib.sha256(encoded).hexdigest() != bundle.source_index.sha256):
            raise ValueError("staged source index does not match its descriptor")
        raw = json.loads(encoded.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        raise ValueError("invalid staged source index JSON") from error
    return _validate_index(raw, bundle.source_root, bundle.project_fingerprint), hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class PreparedDirectInput:
    graph_profiles: Mapping[str, Path]
    metrics_profiles: Mapping[str, Path]
    source_index_path: Path
    graph_fingerprint: str
    project_fingerprint: str
    configuration_id: str
    configuration_sha256: str
    _source_root: Path
    _source_index_sha256: str
    _artifacts: tuple[tuple[Path, str, int], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "graph_profiles", MappingProxyType(dict(self.graph_profiles)))
        object.__setattr__(self, "metrics_profiles", MappingProxyType(dict(self.metrics_profiles)))
        object.__setattr__(self, "_artifacts", tuple(self._artifacts))

    def revalidate(self) -> None:
        for path, digest, size in self._artifacts:
            try:
                data = path.read_bytes()
                if _link_like(path) or not stat.S_ISREG(path.lstat().st_mode) or len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("prepared artifact changed")
            except OSError as error:
                raise ValueError("prepared artifact is unavailable") from error
        raw = json.loads(self.source_index_path.read_text(encoding="utf-8"))
        if hashlib.sha256(self.source_index_path.read_bytes()).hexdigest() != self._source_index_sha256:
            raise ValueError("prepared source index changed")
        _validate_index(raw, self._source_root, self.project_fingerprint)

    def harness_request(self, tenant_id: str, event_id: str) -> HarnessRequest:
        return HarnessRequest(tenant_id, event_id, dict(self.graph_profiles), dict(self.metrics_profiles),
                              self.source_index_path, self.graph_fingerprint, self.project_fingerprint)

    def harness_input_data(self, unique_id: int) -> HarnessInputData:
        return HarnessInputData(unique_id, dict(self.graph_profiles), dict(self.metrics_profiles),
                                self.source_index_path, self.graph_fingerprint, self.project_fingerprint)


def _publish_atomic(runtime: Path, target: Path, encoded: bytes) -> None:
    temporary = runtime / f".source-index.{uuid.uuid4().hex}.tmp"
    descriptor = -1
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1; stream.write(encoded); stream.flush()
            try: os.fsync(stream.fileno())
            except OSError: pass
        try: os.link(temporary, target)
        except OSError as error:
            if error.errno == errno.EEXIST: raise FileExistsError("derived source index already exists") from error
            raise
        if target.resolve(strict=True).parent != runtime or _link_like(target) or not stat.S_ISREG(target.lstat().st_mode):
            try: target.unlink()
            except OSError: pass
            raise ValueError("published source index escaped runtime_directory")
    finally:
        if descriptor >= 0: os.close(descriptor)
        try: temporary.unlink()
        except FileNotFoundError: pass


def prepare_direct_input(bundle: StagedArtifactBundle, resolved: ResolvedRunConfiguration,
                          runtime_directory: Path) -> PreparedDirectInput:
    validate_effective_configuration(resolved)
    validate_staged_bundle(bundle); validate_required_profiles(resolved, bundle)
    runtime = _ordinary_directory(Path(runtime_directory), "runtime_directory")
    raw, source_index_digest = _load_index(bundle)
    derived = runtime / DERIVED_SOURCE_INDEX_NAME
    if derived.exists() or derived.is_symlink(): raise FileExistsError("derived source index already exists")
    project = dict(raw["project"]); project["root"] = str(bundle.source_root.resolve(strict=True))  # type: ignore[arg-type]
    payload = dict(raw); payload["project"] = project
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    _publish_atomic(runtime, derived, encoded)
    descriptors = tuple((item.path, item.sha256, item.size_bytes) for item in
                        (*bundle.graph_artifacts.values(), *bundle.metrics_artifacts.values())) + (
                            (bundle.source_index.path, source_index_digest, bundle.source_index.size_bytes),)
    prepared = PreparedDirectInput(
        {key: value.path for key, value in bundle.graph_artifacts.items()},
        {key: value.path for key, value in bundle.metrics_artifacts.items()}, derived,
        bundle.graph_fingerprint, bundle.project_fingerprint, resolved.configuration_id,
        resolved.configuration_sha256, bundle.source_root, hashlib.sha256(encoded).hexdigest(), descriptors)
    prepared.revalidate()
    return prepared


__all__ = ["PreparedDirectInput", "prepare_direct_input"]
