import json
from pathlib import Path

import pytest

from .core import parse_project
from .logic.analyzer import ProjectAnalyzer


def _import(source: Path, relative: str = "lib/entry.py"):
    analyzer = ProjectAnalyzer(source)
    analyzer.analyze()
    module = next(item for item in analyzer.index.modules if item.relative_path == Path(relative))
    return module.canonical_imports[0]


@pytest.mark.parametrize(
    "copy, env, cmd",
    [
        ("COPY lib /opt/app/lib", "ENV PYTHONPATH=/opt/app/lib", '["python", "/opt/app/lib/entry.py"]'),
        ('COPY ["lib", "/opt/app/lib"]', "ENV PYTHONPATH /opt/app/lib", '["python3.12", "entry.py"]'),
    ],
)
def test_literal_docker_env_and_cmd_add_contextual_root_without_src_main_fallback(
    tmp_path: Path, copy: str, env: str, cmd: str,
) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "helper.py").write_text("value = 0\n", encoding="utf-8")
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\nimport httpx\n", encoding="utf-8")
    workdir = "WORKDIR /opt/app/lib\n" if cmd.endswith('"entry.py"]') else ""
    (source / "Dockerfile").write_text(
        f"FROM python:3.12\n{copy}\n{env}\n{workdir}CMD {cmd}\n", encoding="utf-8",
    )

    imported = _import(source)

    assert (imported.local_module, imported.resolution) == ("lib.helper", "exact")
    dto = json.loads(parse_project(source, tmp_path / "graph.json").read_text(encoding="utf-8"))
    reference = next(item for item in dto["import_references"] if item["name"] == "helper")
    external = next(item for item in dto["import_references"] if item["name"] == "httpx")
    assert (reference["importer_id"], reference["target_id"]) == (
        "file:lib/entry.py", "file:lib/helper.py",
    )
    assert (external["resolution"], external["target_id"]) == ("external", None)


@pytest.mark.parametrize(
    "extra",
    [
        "RUN echo unsafe\n",
        "ADD lib /opt/app/lib\n",
        "ENTRYPOINT [\"python\"]\n",
        "FROM python:3.11\n",
        "# syntax=docker/dockerfile:1\n",
    ],
)
def test_unsupported_dockerfile_discards_all_hints(tmp_path: Path, extra: str) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "helper.py").write_text("value = 0\n", encoding="utf-8")
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    baseline = _import(source)
    (source / "Dockerfile").write_text(
        "FROM python:3.12\nCOPY lib /app/lib\nENV PYTHONPATH=/app/lib\n"
        f"CMD [\"python\", \"/app/lib/entry.py\"]\n{extra}", encoding="utf-8",
    )

    imported = _import(source)

    assert (baseline.local_module, baseline.resolution) == ("helper", "exact")
    assert (imported.local_module, imported.resolution) == (
        baseline.local_module, baseline.resolution,
    )


def test_overlapping_copy_is_ignored_without_changing_baseline(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "lib" / "nested").mkdir(parents=True)
    (source / "helper.py").write_text("value = 0\n", encoding="utf-8")
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    baseline = _import(source)
    (source / "Dockerfile").write_text(
        "FROM python\nCOPY lib /app/lib\nCOPY lib/nested /app/lib/nested\n"
        "ENV PYTHONPATH=/app/lib\nCMD [\"python\", \"/app/lib/entry.py\"]\n",
        encoding="utf-8",
    )

    imported = _import(source)

    assert (baseline.local_module, baseline.resolution) == ("helper", "exact")
    assert (imported.local_module, imported.resolution) == (
        baseline.local_module, baseline.resolution,
    )


def test_conflicting_ci_and_docker_roots_do_not_produce_exact_target(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / ".github" / "workflows").mkdir(parents=True)
    (source / "helper.py").write_text("value = 0\n", encoding="utf-8")
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "runner.py").write_text("pass\n", encoding="utf-8")
    (source / ".github" / "workflows" / "build.yml").write_text(
        "steps:\n  - run: python runner.py\n", encoding="utf-8",
    )
    (source / "Dockerfile").write_text(
        'FROM python\nCOPY lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
        encoding="utf-8",
    )

    imported = _import(source)

    assert imported.resolution == "ambiguous"
    assert imported.local_module is None
    assert set(imported.candidate_modules) == {"helper", "lib.helper"}


def test_cmd_without_env_uses_copied_script_directory(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "Dockerfile").write_text(
        'FROM python\nCOPY lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
        encoding="utf-8",
    )

    imported = _import(source)

    assert (imported.local_module, imported.resolution) == ("lib.helper", "exact")


def test_docker_only_alias_is_not_used_outside_copied_tree(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "other").mkdir()
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "other" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "Dockerfile").write_text(
        'FROM python\nCOPY lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
        encoding="utf-8",
    )

    assert _import(source, "other/entry.py").resolution == "external"


def test_separate_script_and_pythonpath_copies_share_explicit_scope(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "app").mkdir(parents=True)
    (source / "libs").mkdir()
    (source / "other").mkdir()
    (source / "app" / "main.py").write_text("import helper\n", encoding="utf-8")
    (source / "libs" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "libs" / "worker.py").write_text("import main\n", encoding="utf-8")
    (source / "other" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "Dockerfile").write_text(
        "FROM python\nCOPY app /opt/app\nCOPY libs /opt/libs\n"
        'ENV PYTHONPATH=/opt/libs\nCMD ["python", "/opt/app/main.py"]\n',
        encoding="utf-8",
    )

    app_import = _import(source, "app/main.py")
    library_import = _import(source, "libs/worker.py")
    assert (app_import.local_module, app_import.resolution) == ("libs.helper", "exact")
    assert (library_import.local_module, library_import.resolution) == ("app.main", "exact")
    assert _import(source, "other/entry.py").resolution == "external"


@pytest.mark.parametrize("failure", [ValueError("invalid"), RecursionError("deep")])
@pytest.mark.parametrize("json_instruction", ["copy", "cmd"])
def test_json_parser_failure_discards_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception, json_instruction: str,
) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    copy = '["lib", "/app/lib"]' if json_instruction == "copy" else "lib /app/lib"
    (source / "Dockerfile").write_text(
        f'FROM python\nCOPY {copy}\nCMD ["python", "/app/lib/entry.py"]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "parser.logic.docker_import_roots.json.loads",
        lambda _: (_ for _ in ()).throw(failure),
    )

    assert _import(source).resolution == "external"


@pytest.mark.parametrize(
    "dockerfile",
    [
        'COPY lib /app/lib\nFROM python\nCMD ["python", "/app/lib/entry.py"]\n',
        'FROM python\nCOPY lib C:\\\\app\nCMD ["python", "C:\\\\app\\\\entry.py"]\n',
        'FROM python\nCOPY lib /app/lib\nENV PYTHONPATH=/unmapped\nCMD ["python", "/app/lib/entry.py"]\n',
        'FROM python\nCOPY --chown=app lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
        '# Syntax = docker/dockerfile:1\nFROM python\nCOPY lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
    ],
)
def test_invalid_docker_mapping_discards_hint(tmp_path: Path, dockerfile: str) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "Dockerfile").write_text(dockerfile, encoding="utf-8")

    assert _import(source).resolution == "external"


def test_dockerfile_specific_ignore_discards_hint(tmp_path: Path) -> None:
    source = tmp_path / "repository"
    (source / "lib").mkdir(parents=True)
    (source / "lib" / "helper.py").write_text("value = 1\n", encoding="utf-8")
    (source / "lib" / "entry.py").write_text("import helper\n", encoding="utf-8")
    (source / "Dockerfile").write_text(
        'FROM python\nCOPY lib /app/lib\nCMD ["python", "/app/lib/entry.py"]\n',
        encoding="utf-8",
    )
    (source / "Dockerfile.dockerignore").write_text("ignored\n", encoding="utf-8")

    assert _import(source).resolution == "external"
