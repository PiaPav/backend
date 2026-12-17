import json
import os
from pathlib import Path

import pytest

from parser import parse_project


def test_piapav_cli_main_imports_client(tmp_path: Path) -> None:
    configured_path = os.environ.get("PIAPAV_CLI_PATH")
    if configured_path is None:
        pytest.skip("PIAPAV_CLI_PATH is not set")

    checkout_root = Path(configured_path).expanduser()
    if not checkout_root.is_dir():
        pytest.fail(
            "PIAPAV_CLI_PATH must point to an existing checkout directory; "
            f"got {checkout_root!s}"
        )

    expected_sources = (checkout_root / "src" / "main.py", checkout_root / "src" / "client.py")
    missing_sources = [str(path) for path in expected_sources if not path.is_file()]
    if missing_sources:
        pytest.fail(
            "PIAPAV_CLI_PATH does not point to the expected checkout root; "
            f"missing files: {missing_sources!r}"
        )

    graph_path = parse_project(checkout_root, tmp_path / "piapav-cli-graph.json")
    graph = json.loads(graph_path.read_text(encoding="utf-8"))
    import_edges = [
        edge
        for edge in graph["edges"]
        if edge["kind"] == "imports"
    ]
    expected_edge = {
        "source_id": "file:src/main.py",
        "target_id": "file:src/client.py",
    }

    assert any(
        edge["source_id"] == expected_edge["source_id"]
        and edge["target_id"] == expected_edge["target_id"]
        for edge in import_edges
    ), (
        f"missing exact imports edge {expected_edge!r} while parsing {checkout_root!s}; "
        f"imports edges: {import_edges!r}; diagnostics: {graph['diagnostics']!r}"
    )

    httpx_references = [
        reference
        for reference in graph["import_references"]
        if reference["name"] == "httpx"
    ]
    assert httpx_references, "expected the checkout to import external package httpx"
    assert all(
        reference["resolution"] == "external" and reference["target_id"] is None
        for reference in httpx_references
    )

    close_method = next(
        node for node in graph["nodes"]
        if node["kind"] == "method"
        and node["path"] == "src/client.py"
        and node["qualified_name"].endswith(".Client.close")
    )
    close_calls = [
        callsite for callsite in graph["callsites"]
        if callsite["location"]["path"] == "src/main.py"
        and callsite["expression"] == "client.close()"
    ]
    assert close_calls
    assert all(
        callsite["resolution"] == "exact"
        and callsite["target_id"] == close_method["id"]
        for callsite in close_calls
    )
    assert any(
        edge["kind"] == "calls"
        and edge["target_id"] == close_method["id"]
        and any(callsite["caller_id"] == edge["source_id"] for callsite in close_calls)
        for edge in graph["edges"]
    )
