import json
from pathlib import Path

from parser import parse_project, parse_project_with_source_index, starter


def test_canonical_fields_extend_legacy_and_keep_existing_ids(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Item: pass\n"
        "class Owner:\n"
        "    declared: Item\n"
        "    def __init__(self): self.started = Item()\n"
        "    async def update(self, flag):\n"
        "        if flag: self.later: Item = Item()\n"
        "    def read(self): return self.started, self.later\n",
        encoding="utf-8",
    )

    legacy = starter(source)["body"][0]["file"]["classes"][1]["fields"]
    assert {field["name"] for field in legacy} == {"declared", "started"}
    dto = json.loads(
        parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8")
    )
    nodes = {node["id"]: node for node in dto["nodes"]}
    fields = {
        node["qualified_name"]: node
        for node in nodes.values()
        if node["kind"] == "field"
    }
    assert set(fields) == {"model.Owner.declared", "model.Owner.started", "model.Owner.later"}
    assert fields["model.Owner.declared"]["id"].startswith("field:model.py:3:4:")
    assert fields["model.Owner.started"]["id"].startswith("field:model.py:4:")
    item_id = next(
        node["id"] for node in nodes.values()
        if node["qualified_name"] == "model.Item"
    )
    typed = {
        edge["source_id"]
        for edge in dto["edges"]
        if edge["kind"] == "field_type" and edge["target_id"] == item_id
    }
    assert typed == {field["id"] for field in fields.values()}
    accessed = {
        nodes[edge["target_id"]]["qualified_name"]
        for edge in dto["edges"]
        if edge["kind"] == "accesses_field"
    }
    assert accessed == {"model.Owner.started", "model.Owner.later"}
    access_edges = [edge for edge in dto["edges"] if edge["kind"] == "accesses_field"]
    assert access_edges
    assert {edge["access_mode"] for edge in access_edges} == {"read"}
    assert all(edge["access_mode"] != "write" for edge in access_edges)


def test_legacy_constructor_field_keeps_priority_over_earlier_method(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    def prepare(self): self.value = 0\n"
        "    def __init__(self): self.value = 1\n",
        encoding="utf-8",
    )

    legacy = starter(source)["body"][0]["file"]["classes"][0]["fields"][0]
    dto = json.loads(
        parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8")
    )
    field = next(node for node in dto["nodes"] if node["kind"] == "field")

    assert legacy["name"] == "value"
    assert field["id"].startswith("field:model.py:3:")


def test_fields_reject_unsafe_methods_targets_and_false_receivers(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    @staticmethod\n    def static(self): self.static = 1\n"
        "    @classmethod\n    def classed(self): self.classed = 1\n"
        "    @property\n    def prop(self): self.property = 1\n"
        "    def rebound(self):\n        self = other\n        self.false = 1\n"
        "    def invalid(self):\n        self.a = self.b = 1\n        self.c += 1\n"
        "    def nested(self):\n        def inner(): self.hidden = 1\n"
        "    def valid(self):\n        self.good = 1\n        return other.good\n",
        encoding="utf-8",
    )
    dto = json.loads(
        parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8")
    )
    nodes = {node["id"]: node for node in dto["nodes"]}
    fields = [node for node in nodes.values() if node["kind"] == "field"]
    assert [field["qualified_name"] for field in fields] == ["model.Owner.good"]
    assert not any(edge["kind"] == "accesses_field" for edge in dto["edges"])


def test_self_bindings_include_patterns_and_evaluated_nested_declarations(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    def pattern_as(self, value):\n"
        "        match value:\n            case self: self.as_field = 1\n"
        "    def pattern_star(self, value):\n"
        "        match value:\n            case [*self]: self.star_field = 1\n"
        "    def pattern_rest(self, value):\n"
        "        match value:\n            case {**self}: self.rest_field = 1\n"
        "    def nested_default(self):\n"
        "        def inner(value=(self := object())): pass\n"
        "        self.default_field = 1\n"
        "    def nested_decorator(self):\n"
        "        @(self := decorate)\n"
        "        def inner(): pass\n"
        "        self.decorator_field = 1\n"
        "    def nested_annotation(self):\n"
        "        def inner(value: (self := object())): pass\n"
        "        self.annotation_field = 1\n"
        "    def nested_base(self):\n"
        "        class Inner((self := Base)): pass\n"
        "        self.base_field = 1\n"
        "    def lambda_default(self):\n"
        "        callback = lambda value=(self := object()): value\n"
        "        self.lambda_field = 1\n"
        "    def nested_body(self):\n"
        "        def inner(): self.body_only = 1\n"
        "        self.kept = 1\n",
        encoding="utf-8",
    )

    dto = json.loads(
        parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8")
    )
    fields = [node for node in dto["nodes"] if node["kind"] == "field"]
    assert [field["qualified_name"] for field in fields] == ["model.Owner.kept"]


def test_comprehension_self_target_only_shadows_its_scope(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    value: int\n"
        "    def read(self, items):\n"
        "        before = [item for item in self.value]\n"
        "        shadowed = [self.value for self in self.value]\n"
        "        shadowed_later = [self.value for item in self.value for self in self.value]\n"
        "        after = [self.value for item in items]\n",
        encoding="utf-8",
    )

    dto = json.loads(
        parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8")
    )
    nodes = {node["id"]: node for node in dto["nodes"]}
    accesses = [
        edge for edge in dto["edges"]
        if edge["kind"] == "accesses_field"
        and nodes[edge["target_id"]]["qualified_name"] == "model.Owner.value"
    ]
    assert len(accesses) == 4
    assert all(edge["access_mode"] == "read" for edge in accesses)


def test_semantics8_field_modes_preserve_read_ids_and_source_index(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    value: int\n"
        "    other: int\n"
        "    annotation_only: int\n"
        "    def first(self):\n"
        "        before = self.value\n"
        "        self.value = self.other\n"
        "    def second(self):\n"
        "        seen = self.other\n"
        "        self.value += self.other\n"
        "        self.annotation_only: int\n"
        "        del self.other\n",
        encoding="utf-8",
    )
    default_graph_path, default_index_path = parse_project_with_source_index(
        source, tmp_path / "default.json", tmp_path / "default-index.json",
    )
    explicit_graph_path, explicit_index_path = parse_project_with_source_index(
        source, tmp_path / "explicit.json", tmp_path / "explicit-index.json",
        parser_semantics_version=7,
    )
    v8_graph_path, v8_index_path = parse_project_with_source_index(
        source, tmp_path / "v8.json", tmp_path / "v8-index.json",
        parser_semantics_version=8,
    )

    assert default_graph_path.read_bytes() == explicit_graph_path.read_bytes()
    assert default_index_path.read_bytes() == explicit_index_path.read_bytes() == v8_index_path.read_bytes()
    v7 = json.loads(default_graph_path.read_text(encoding="utf-8"))
    v8 = json.loads(v8_graph_path.read_text(encoding="utf-8"))
    v7_reads = [edge for edge in v7["edges"] if edge["kind"] == "accesses_field"]
    v8_reads = [
        edge for edge in v8["edges"]
        if edge["kind"] == "accesses_field" and edge["access_mode"] == "read"
    ]
    assert v8["parser_semantics_version"] == 8
    assert [edge["id"] for edge in v8_reads] == [edge["id"] for edge in v7_reads]
    assert sorted(edge["access_mode"] for edge in v8["edges"] if edge["kind"] == "accesses_field") == [
        "read", "read", "read", "read", "read_write", "write",
    ]
    assert not any(
        edge["location"]["line"] in {11, 12}
        for edge in v8["edges"] if edge["kind"] == "accesses_field"
    )


def test_annotated_complex_targets_preserve_read_order_and_ordinals(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "model.py").write_text(
        "class Owner:\n"
        "    first: int\n"
        "    second: int\n"
        "    target: object\n"
        "    def update(self):\n"
        "        self.target[self.first]: self.second = self.first\n"
        "        self.target[self.second]: self.first\n"
        "        self.target: self.first\n",
        encoding="utf-8",
    )

    v7 = json.loads(parse_project(
        source, tmp_path / "v7.json", parser_semantics_version=7,
    ).read_text(encoding="utf-8"))
    v8 = json.loads(parse_project(
        source, tmp_path / "v8.json", parser_semantics_version=8,
    ).read_text(encoding="utf-8"))
    expected_ids = [
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:4:4:Owner.target:6:8:1",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:2:4:Owner.first:6:20:2",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:3:4:Owner.second:6:33:3",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:2:4:Owner.first:6:47:4",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:4:4:Owner.target:7:8:5",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:3:4:Owner.second:7:20:6",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:2:4:Owner.first:7:34:7",
        "accesses_field:method:model.py:5:4:Owner.update->field:model.py:2:4:Owner.first:8:21:8",
    ]
    by_ordinal = lambda edge: int(edge["id"].rsplit(":", 1)[1])

    assert [
        edge["id"] for edge in sorted(
            (edge for edge in v7["edges"] if edge["kind"] == "accesses_field"),
            key=by_ordinal,
        )
    ] == expected_ids
    assert [
        edge["id"] for edge in sorted(
            (
                edge for edge in v8["edges"]
                if edge["kind"] == "accesses_field" and edge["access_mode"] == "read"
            ),
            key=by_ordinal,
        )
    ] == expected_ids
    assert not any(
        edge["access_mode"] == "write" and edge["location"]["line"] in {7, 8}
        for edge in v8["edges"] if edge["kind"] == "accesses_field"
    )
