import json
from pathlib import Path

from parser import parse_project


def _calls(tmp_path: Path, files: dict[str, str]) -> list[dict]:
    source = tmp_path / "source"
    source.mkdir()
    for name, content in files.items():
        (source / name).write_text(content, encoding="utf-8")
    graph = parse_project(source, tmp_path / "graph.json")
    return json.loads(graph.read_text(encoding="utf-8"))["callsites"]


def test_parameter_class_annotations_resolve_only_simple_declared_types(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {
        "provider.py": "class Client:\n    def request(self): pass\n",
        "consumer.py": (
            "import provider as api\nfrom provider import Client\n"
            "def bare(value: Client): value.request()\n"
            "def quoted(value: 'Client'): value.request()\n"
            "def qualified(value: api.Client): value.request()\n"
            "def quoted_qualified(value: 'api.Client'): value.request()\n"
            "def generic(value: list[Client]): value.request()\n"
            "def union(value: Client | None): value.request()\n"
            "def called(value: make_type()): value.request()\n"
            "def unknown(value: Missing): value.request()\n"
        ),
    })

    requests = sorted(
        (call for call in calls if call["expression"] == "value.request()"),
        key=lambda call: call["location"]["line"],
    )
    assert [call["resolution"] for call in requests] == [
        "exact", "exact", "exact", "exact",
        "dynamic", "dynamic", "dynamic", "dynamic",
    ]


def test_parameter_annotations_require_an_unshadowed_declaration(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {
        "provider.py": "class Client:\n    def request(self): pass\n",
        "consumer.py": (
            "from provider import Client\n"
            "def parameter_named(Client, imported_value: Client): imported_value.request()\n"
            "Client = object()\n"
            "def shadowed_before(shadowed_value: Client): shadowed_value.request()\n"
            "def local(local_value: Alias):\n"
            "    class Alias:\n        def request(self): pass\n"
            "    local_value.request()\n"
        ),
    })

    requests = {
        call["expression"]: call
        for call in calls
        if call["expression"].endswith(".request()")
    }
    assert requests["imported_value.request()"]["resolution"] == "exact"
    assert requests["shadowed_value.request()"]["resolution"] == "dynamic"
    assert requests["local_value.request()"]["resolution"] == "dynamic"


def test_unshadowed_builtin_name_calls_are_external_after_exact_resolution(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {
        "sample.py": (
            "def exact(): pass\nexact()\nlen([])\nunknown()\n"
            "def parameter(len): len([])\n"
            "def local():\n    print = lambda value: value\n    print('x')\n"
        ),
    })

    by_expression: dict[str, list[dict]] = {}
    for call in calls:
        by_expression.setdefault(call["expression"], []).append(call)

    assert by_expression["exact()"][0]["resolution"] == "exact"
    assert sorted(call["resolution"] for call in by_expression["len([])"]) == [
        "dynamic", "external",
    ]
    assert by_expression["unknown()"][0]["resolution"] == "unresolved"
    assert by_expression["print('x')"][0]["resolution"] == "dynamic"


def test_variadic_annotations_do_not_type_their_runtime_containers(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {
        "provider.py": "class Client:\n    def request(self): pass\n",
        "consumer.py": (
            "from provider import Client\n"
            "def collect(*args: Client, **kwargs: Client):\n"
            "    args.request()\n    kwargs.request()\n"
        ),
    })

    requests = [call for call in calls if call["expression"].endswith(".request()")]
    assert [call["resolution"] for call in requests] == ["dynamic", "dynamic"]


def test_declaration_annotation_scope_freezes_all_lexical_ancestors(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {
        "provider.py": "class Client:\n    def request(self): pass\n",
        "consumer.py": (
            "class ModuleLate:\n"
            "    def plain(self, value: Client): value.request()\n"
            "    def quoted(self, value: 'Client'): value.request()\n"
            "from provider import Client\n"
            "class ClassLate:\n"
            "    def plain(self, value: LocalClient): value.request()\n"
            "    from provider import Client as LocalClient\n"
            "    def quoted(self, value: 'LaterClient'): value.request()\n"
            "    from provider import Client as LaterClient\n"
        ),
    })

    requests = [call for call in calls if call["expression"] == "value.request()"]
    assert [call["resolution"] for call in requests] == [
        "dynamic", "dynamic", "dynamic", "dynamic",
    ]


def test_non_callable_builtin_names_are_not_classified_as_builtin_calls(tmp_path: Path) -> None:
    calls = _calls(tmp_path, {"sample.py": "Ellipsis()\nNotImplemented()\nlen([])\n"})

    by_expression = {call["expression"]: call["resolution"] for call in calls}
    assert by_expression == {
        "Ellipsis()": "unresolved",
        "NotImplemented()": "unresolved",
        "len([])": "external",
    }
