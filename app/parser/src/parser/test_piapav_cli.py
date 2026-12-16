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
