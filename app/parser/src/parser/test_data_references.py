import json
from pathlib import Path

from parser.core import parse_project


def test_semantics9_collects_only_conservatively_exact_data_reads(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "values.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "consumer.py").write_text(
        "from values import VALUE\nimport values as data\nLOCAL = VALUE\n"
        "def read():\n    return LOCAL + VALUE + data.VALUE\n"
        "def shadow(VALUE):\n    return VALUE\n",
        encoding="utf-8",
    )
    v8 = json.loads(parse_project(source, tmp_path / "v8.json", parser_semantics_version=8).read_text())
    v9 = json.loads(parse_project(source, tmp_path / "v9.json", parser_semantics_version=9).read_text())
    assert "data_references" not in v8
    assert {item["expression"] for item in v9["data_references"] if item["resolution"] == "exact"} == {
        "VALUE", "LOCAL", "data.VALUE",
    }
    assert all(edge["kind"] != "accesses_data" for edge in v8["edges"])
    assert sum(edge["kind"] == "accesses_data" for edge in v9["edges"]) == len(v9["data_references"])
    shadow_owner = next(node["id"] for node in v9["nodes"] if node["qualified_name"] == "consumer.shadow")
    assert all(item["owner_id"] != shadow_owner for item in v9["data_references"])


def test_semantics9_rhs_precedes_rebinding_and_duplicate_constants_are_not_exact(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "mod.py").write_text("VALUE = 1\nCOPY = VALUE\nVALUE = VALUE + 1\n", encoding="utf-8")
    graph = json.loads(parse_project(source, tmp_path / "graph.json", parser_semantics_version=9).read_text())
    references = [item for item in graph["data_references"] if item["expression"] == "VALUE"]
    assert references
    assert all(item["resolution"] != "exact" for item in references)
    assert not any(edge["kind"] == "accesses_data" for edge in graph["edges"])


def test_semantics9_rejects_annotation_shadow_and_cross_scope_rebinding(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "values.py").write_text("VALUE = 1\nONLY_ANNOTATED: int\n", encoding="utf-8")
    (source / "consumer.py").write_text(
        "from values import VALUE, ONLY_ANNOTATED\n"
        "def changed():\n    global VALUE\n    VALUE += 1\n    return VALUE\n"
        "def local():\n    print(VALUE)\n    for VALUE in (): pass\n"
        "def annotation():\n    return ONLY_ANNOTATED\n",
        encoding="utf-8",
    )
    graph = json.loads(parse_project(source, tmp_path / "graph.json", parser_semantics_version=9).read_text())
    assert not any(item["resolution"] == "exact" for item in graph["data_references"])


def test_semantics9_rejects_string_target_global_rebindings(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "values.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "consumer.py").write_text(
        "from values import VALUE\n"
        "def except_target():\n"
        "    global VALUE\n"
        "    try: pass\n"
        "    except Exception as VALUE: pass\n"
        "    return VALUE\n"
        "def match_as(subject):\n"
        "    global VALUE\n"
        "    match subject:\n"
        "        case VALUE: pass\n"
        "    return VALUE\n"
        "def match_star(subject):\n"
        "    global VALUE\n"
        "    match subject:\n"
        "        case [*VALUE]: pass\n"
        "    return VALUE\n"
        "def match_mapping(subject):\n"
        "    global VALUE\n"
        "    match subject:\n"
        "        case {**VALUE}: pass\n"
        "    return VALUE\n",
        encoding="utf-8",
    )
    graph = json.loads(parse_project(source, tmp_path / "graph.json", parser_semantics_version=9).read_text())
    references = [item for item in graph["data_references"] if item["expression"] == "VALUE"]
    assert references
    assert all(item["resolution"] != "exact" for item in references)
    assert not any(edge["kind"] == "accesses_data" for edge in graph["edges"])


def test_semantics9_resolves_import_kinds_per_top_level_statement(tmp_path: Path) -> None:
    source = tmp_path / "source"
    package = source / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("PACKAGE_VALUE = 1\n", encoding="utf-8")
    (package / "child.py").write_text("CHILD_VALUE = 2\n", encoding="utf-8")
    (source / "consumer.py").write_text(
        "import pkg\nfrom pkg import child\nfrom pkg import PACKAGE_VALUE\n"
        "A = pkg.PACKAGE_VALUE\nB = child.CHILD_VALUE\nC = PACKAGE_VALUE\n"
        "def nested():\n    import pkg as hidden\n    return hidden.PACKAGE_VALUE\n",
        encoding="utf-8",
    )
    graph = json.loads(parse_project(source, tmp_path / "graph.json", parser_semantics_version=9).read_text())
    exact = {item["expression"] for item in graph["data_references"] if item["resolution"] == "exact"}
    assert exact == {"pkg.PACKAGE_VALUE", "child.CHILD_VALUE", "PACKAGE_VALUE"}


def test_semantics9_keeps_callable_defaults_but_rejects_star_imports(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "values.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "safe.py").write_text(
        "from values import VALUE\ndef read(argument=VALUE):\n    return VALUE\n", encoding="utf-8",
    )
    (source / "unsafe.py").write_text(
        "from values import *\ndef read():\n    return VALUE\n", encoding="utf-8",
    )
    graph = json.loads(parse_project(source, tmp_path / "graph.json", parser_semantics_version=9).read_text())
    safe = [item for item in graph["data_references"] if item["location"]["path"] == "safe.py"]
    unsafe = [item for item in graph["data_references"] if item["location"]["path"] == "unsafe.py"]
    assert len(safe) == 2 and all(item["resolution"] == "exact" for item in safe)
    assert not any(item["resolution"] == "exact" for item in unsafe)
