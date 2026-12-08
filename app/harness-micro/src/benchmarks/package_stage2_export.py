"""Package an existing producer export without regenerating analysis artifacts."""

import argparse
import hashlib
import json
import re
import shutil
import stat
import tempfile
from pathlib import Path

from benchmarks.artifacts import _link_like, _relative_path, _tree_files, load_artifact_bundle
from benchmarks.config import load_config
from benchmarks.project import load_project
from benchmarks.run_store import _rename_directory_no_replace
from benchmarks.runners.direct_input import _validate_index
from benchmarks.runners.run_configuration import resolve_run_configuration, validate_required_profiles


SCENARIOS = {
    "baseline": ("aggregate.overview", "metrics.overview"),
    "context-compact": ("inventory.minimal", "metrics.aggregate"),
    "context-architecture": ("aggregate.packages", "metrics.architecture"),
}
GRAPH = ("canonical.full", "aggregate.overview", "aggregate.packages", "inventory.minimal",
         "dependency.files", "dependency.architecture", "calls.topology", "calls.detailed",
         "objects.metrics_basis", "structure.declarations", "types.topology")
METRICS = tuple(f"metrics.{name}" for name in ("full", "overview", "aggregate", "architecture", "objects", "quality"))
SUMMARIES = {"aggregate.overview", "aggregate.packages", "inventory.minimal"}
LOOKUP = {"class": "classes", "method": "methods", "function": "functions", "constant": "constants"}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def _json(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _version(owner, key, expected):
    if type(owner.get(key)) is not int or owner[key] != expected:
        raise ValueError(f"invalid {key}: expected {expected}")


def _fingerprint(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("invalid fingerprint")
    return value


def _check_envelope_fingerprint(raw, kind, family):
    field = f"{family}_fingerprint"
    content = {key: value for key, value in raw.items() if key != field}
    # Match the producer's canonical ordering without changing export bytes.
    payload = content["payload"] = dict(raw["payload"])

    def sort_rows(container, name, *keys):
        if isinstance(container.get(name), list):
            container[name] = sorted(container[name], key=lambda row: tuple(
                row.get(key, "") if isinstance(row, dict) else "" for key in keys
            ))

    if kind == "graph" and family == "view":
        for name in ("nodes", "edges", "import_references", "callsites", "type_references"):
            sort_rows(payload, name, "id")
        sort_rows(payload, "owner_structural_facts", "owner_id")
        if isinstance(payload.get("module_call_owner_ids"), list):
            payload["module_call_owner_ids"] = sorted(payload["module_call_owner_ids"], key=str)
    elif family == "summary":
        sort_rows(payload, "roots", "id")
        if isinstance(payload.get("diagnostics"), dict):
            payload["diagnostics"] = dict(payload["diagnostics"])
            sort_rows(payload["diagnostics"], "by_kind_status", "kind", "status")
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if raw.get(field) != hashlib.sha256(encoded).hexdigest():
        raise ValueError(f"invalid or mismatched {field}")


def _check_canonical_file_paths(nodes, files):
    paths = set()
    for node in nodes:
        if node["kind"] != "file":
            continue
        path = node.get("path")
        if not isinstance(path, str) or path not in files or path in paths:
            raise ValueError(f"invalid or duplicate canonical file node path: {path!r}")
        paths.add(path)
    if paths != set(files):
        raise ValueError("canonical file node paths differ from source index")


def _profile(raw, kind, profile, version):
    # Full artifacts are the native formats, without an embedded profile label.
    if profile == "canonical.full":
        _version(raw, "schema_version", 1)
        _version(raw, "parser_semantics_version", 7)
        if not all(isinstance(raw[key], list) for key in ("nodes", "edges", "callsites")):
            raise ValueError("invalid canonical graph")
        return _fingerprint(raw["project"]["fingerprint"])
    if profile == "metrics.full":
        _version(raw, "schema_version", 1)
        _version(raw, "metrics_semantics_version", 4)
        _version(raw["input"], "graph_schema_version", 1)
        if not isinstance(raw["metrics"], dict):
            raise ValueError("invalid full metrics")
        return _fingerprint(raw["input"]["graph_fingerprint"])
    family = "summary" if profile in SUMMARIES else "view"
    _version(raw, f"{family}_schema_version", 1)
    _version(raw["profile"], "version", version)
    if (raw["profile"]["id"] != profile or raw["artifact_kind"] != f"{kind}_{family}"
            or not isinstance(raw["payload"], dict)):
        raise ValueError(f"invalid profile identity or payload: {profile}")
    if profile == "aggregate.packages":
        _version(raw["payload"], "wire_format", 2)
    _check_envelope_fingerprint(raw, kind, family)
    source = raw["source"]
    _version(source, "graph_schema_version", 1)
    if kind == "graph":
        _version(source, "parser_semantics_version", 7)
    else:
        _version(source, "metrics_schema_version", 1)
        _version(source, "metrics_semantics_version", 4)
    return _fingerprint(source["graph_fingerprint"])


def _adapt_index(index):
    qualified = {key: {} for key in LOOKUP.values()}
    by_name = {key: {} for key in LOOKUP.values()}
    for source_id, symbol in sorted(index["symbols"].items()):
        kind = symbol["kind"]
        if kind != "class":
            if "methods" in symbol or "fields" in symbol:
                raise ValueError("unexpected raw non-class member catalogs")
            symbol.update(methods={}, fields={})
        if kind in LOOKUP:
            key = LOOKUP[kind]
            name = symbol["qualified_name"].replace(".", "::") if kind == "method" else symbol["qualified_name"]
            qualified[key].setdefault(f"{symbol['file']}::{name}", []).append(source_id)
            by_name[key].setdefault(symbol["name"], []).append(source_id)
    if index["lookup"] != qualified:
        raise ValueError("raw qualified lookup is inconsistent")
    index["lookup"] = by_name
    return index


def _ordinary(path, *, directory):
    for parent in reversed(path.parents):
        if _link_like(parent) or not parent.is_dir():
            raise ValueError(f"invalid parent directory: {parent}")
    mode = path.lstat().st_mode
    if _link_like(path) or not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
        raise ValueError(f"not an ordinary {'directory' if directory else 'file'}: {path}")


def _absolute(path):
    path = Path(path)
    if ".." in path.parts or path.anchor and not path.is_absolute():
        raise ValueError(f"unsafe path: {path}")
    return path.absolute()


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _descriptor(path, data):
    return dict(path=path, sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data), schema_version=1)


def package_stage2_export(raw_export: Path, card: Path, output: Path) -> Path:
    """Return the new manifest path. Card is benchmark.yml or its containing directory."""
    raw_export, card, output = map(_absolute, (raw_export, card, output))
    if card.name == "benchmark.yml":
        card = card.parent
    _ordinary(raw_export, directory=True)
    _ordinary(card / "benchmark.yml", directory=False)
    _ordinary(output.parent, directory=True)
    output = output.parent.resolve(strict=True) / output.name
    if any(output.is_relative_to(root.resolve(strict=True)) for root in (raw_export, card)):
        raise ValueError("output must be separate from raw export and card")
    try:
        output.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(f"output already exists: {output}")
    source = card / "project"
    load_project(card)

    def read(name):
        path = raw_export / name
        _ordinary(path, directory=False)
        return path.read_bytes()

    required = {"canonical.full", "metrics.full", "dependency.files", "calls.topology", "metrics.objects"}
    required.update(profile for pair in SCENARIOS.values() for profile in pair)
    if card.name == "coupled_class":
        required.add("calls.detailed")
    artifacts = {}
    groups = {"graph": {}, "metrics": {}}
    try:
        index = _adapt_index(_json(read("source_index.json")))
        source_fp = _fingerprint(index["project"]["fingerprint"])
        if set(index["files"]) != {p.relative_to(source).as_posix() for p in _tree_files(source)}:
            raise ValueError("source path set differs from raw source index")
        _validate_index(index, source, source_fp)
        graph_fp = None
        for kind, profiles in (("graph", GRAPH), ("metrics", METRICS)):
            for profile in profiles:
                version = 2 if profile == "aggregate.packages" else 1
                name = f"{kind}__{profile.replace('.', '_')}__v{version}.json"
                path = raw_export / name
                try:
                    path.lstat()
                except FileNotFoundError:
                    if profile not in required:
                        continue
                    raise
                data = read(name)
                raw = _json(data)
                fingerprint = _profile(raw, kind, profile, version)
                if profile == "canonical.full":
                    _check_canonical_file_paths(raw["nodes"], index["files"])
                    graph_fp = fingerprint
                if fingerprint != graph_fp or fingerprint == source_fp:
                    raise ValueError(f"graph/source fingerprint mismatch: {profile}")
                groups[kind][profile] = _descriptor(name, data)
                artifacts[name] = data
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("malformed raw export") from error

    source_files = {}
    for name, descriptor in index["files"].items():
        path = source.joinpath(*_relative_path(name, "source path").parts)
        _ordinary(path, directory=False)
        data = path.read_bytes()
        if _descriptor(name, data)["sha256"] != descriptor["sha256"] or len(data) != descriptor["size_bytes"]:
            raise ValueError(f"source bytes differ: {name}")
        source_files[name] = data

    index_name = "source_index.benchmark.json"
    artifacts[index_name] = _encode(index)
    manifest = dict(schema_version=1, producer=dict(service="local-export", version="unknown"),
                    source=dict(path="source", project_fingerprint=source_fp),
                    source_index=dict(**_descriptor(index_name, artifacts[index_name]), project_fingerprint=source_fp),
                    graph_profiles=dict(parser_semantics_version=7, graph_fingerprint=graph_fp, artifacts=groups["graph"]),
                    metrics_profiles=dict(metrics_semantics_version=4, graph_fingerprint=graph_fp, artifacts=groups["metrics"]))
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        (temporary / "source").mkdir()
        artifacts.update({f"source/{name}": data for name, data in source_files.items()})
        for name, data in artifacts.items():
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
        manifest_path = temporary / "manifest.json"
        with manifest_path.open("xb") as stream:
            stream.write(_encode(manifest))
        bundle = load_artifact_bundle(manifest_path)
        _validate_index(_json(bundle.source_index.path.read_bytes()), bundle.source_root, bundle.project_fingerprint)
        config = load_config()
        for configuration in SCENARIOS:
            validate_required_profiles(resolve_run_configuration(config, configuration), bundle)
        _rename_directory_no_replace(temporary, output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return output / "manifest.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_export", type=Path)
    parser.add_argument("card", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        print(package_stage2_export(args.raw_export, args.card, args.output))
    except (ValueError, OSError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
