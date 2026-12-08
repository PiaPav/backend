from pathlib import Path

from benchmarks.evidence import load_evidence_bundle
from benchmarks.project import load_project


ROOT = Path(__file__).resolve().parents[1]


def test_load_and_select_cycle_evidence() -> None:
    oracle = load_project(ROOT / "projects" / "import_cycle")
    evidence = load_evidence_bundle(ROOT / "producer_exports" / "import_cycle" / "manifest.json", oracle)

    assert evidence.binding["schema_version"] == 1
    assert evidence.binding["source"]["status"] == "verified"
    selected = evidence.select(oracle.expected_findings)
    assert set(selected) == {"graph", "metrics"}
    finding = selected["graph"]["findings"][0]
    assert finding["status"] == "available"
    assert finding["profile"] == "dependency.files"
    assert {(row["source_id"], row["target_id"]) for row in finding["rows"]} == {
        ("file:package_a/service.py", "file:package_b/repository.py"),
        ("file:package_b/repository.py", "file:package_a/service.py"),
    }
    assert selected["metrics"]["findings"] == []
    judging = evidence.select_for_judging(oracle.expected_findings)
    assert judging["graph"]["status"] == "available"
    assert judging["metrics"] == {"status": "missing", "reason": "evidence_not_found",
                                  "schema_version": 1, "findings": []}


def test_binding_contains_hashes_not_artifact_paths_or_model_input() -> None:
    oracle = load_project(ROOT / "projects" / "import_cycle")
    evidence = load_evidence_bundle(ROOT / "producer_exports" / "import_cycle" / "manifest.json", oracle)

    encoded = str(evidence.binding)
    assert "graph__dependency_files" not in encoded
    assert "model" not in evidence.binding
    assert all(set(row) == {"path", "sha256", "size_bytes"} for row in evidence.binding["source"]["files"])
