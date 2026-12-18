from pathlib import Path

import pytest

from parser.logic.workflow_import_roots import workflow_import_roots


def test_literal_block_runs_and_working_directory_key_order(tmp_path: Path) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "one").mkdir()
    (project / "two").mkdir()
    (project / "three").mkdir()
    for directory in ("one", "two", "three"):
        (project / directory / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(
        "steps:\n"
        "  - run: |\n      python one/main.py\n"
        "  - working-directory: two\n    run: |-\n      python main.py\n"
        "  - run: >-\n      pyinstaller\n      --onefile\n      three/main.py\n",
        encoding="utf-8",
    )

    assert workflow_import_roots(project, workflow) == [
        Path("one"), Path("two"), Path("three"),
    ]


def test_workflow_hints_fail_closed_for_unsupported_or_unrelated_yaml(tmp_path: Path) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "app").mkdir()
    (project / "app" / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(
        "env:\n  run: python app/main.py\n"
        "description: |\n  run: python app/main.py\n"
        "steps:\n"
        "  - script:\n      run: python app/main.py\n"
        "  - run: |\n      python app/main.py\n      echo unsafe\n"
        "  - run: >-\n      python app/main.py\n\n      echo unsafe\n"
        "  - run: python $ROOT/main.py\n"
        "  - run: python app/main.py\n    shell: bash\n"
        "  - uses: owner/action@v1\n    run: python app/main.py\n"
        "  - working-directory: ../outside\n    run: python app/main.py\n",
        encoding="utf-8",
    )

    assert workflow_import_roots(project, workflow) == []


def test_defaults_disable_all_hints_in_workflow(tmp_path: Path) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "app").mkdir()
    (project / "app" / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(
        "defaults:\n  run:\n    working-directory: app\n"
        "steps:\n  - run: python app/main.py\n",
        encoding="utf-8",
    )

    assert workflow_import_roots(project, workflow) == []


@pytest.mark.parametrize("value", ["{}", "{run: {working-directory: app}}", "'disabled'", '"disabled"'])
def test_flow_or_quoted_defaults_disable_all_hints(tmp_path: Path, value: str) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "app").mkdir()
    (project / "app" / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(
        f"defaults: {value}\nsteps:\n  - run: python app/main.py\n",
        encoding="utf-8",
    )

    assert workflow_import_roots(project, workflow) == []


@pytest.mark.parametrize("key", ["'defaults'", '"defaults"'])
@pytest.mark.parametrize("scope", ["workflow", "job"])
def test_quoted_defaults_keys_disable_all_hints(
    tmp_path: Path, key: str, scope: str,
) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "app").mkdir()
    (project / "app" / "main.py").write_text("pass\n", encoding="utf-8")
    defaults = f"{key}: {{run: {{working-directory: app}}}}"
    if scope == "workflow":
        content = f"{defaults}\nsteps:\n  - run: python app/main.py\n"
    else:
        content = (
            "jobs:\n  build:\n"
            f"    {defaults}\n"
            "    steps:\n      - run: python app/main.py\n"
        )
    workflow.write_text(content, encoding="utf-8")

    assert workflow_import_roots(project, workflow) == []


def test_only_top_level_or_direct_job_steps_are_structural(tmp_path: Path) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    for directory in ("legacy", "job", "nested", "scalar"):
        (project / directory).mkdir()
        (project / directory / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(
        "description: |\n  steps:\n    - run: python scalar/main.py\n"
        "steps:\n  - run: python legacy/main.py\n"
        "jobs:\n"
        "  build:\n"
        "    metadata:\n"
        "      steps:\n"
        "        - run: python nested/main.py\n"
        "    steps:\n"
        "      - run: python job/main.py\n",
        encoding="utf-8",
    )

    assert workflow_import_roots(project, workflow) == [Path("legacy"), Path("job")]


@pytest.mark.parametrize(
    "command",
    [
        "pyinstaller --name output app/main.py",
        "pyinstaller --name=output app/main.py",
        "pyinstaller -F app/main.py",
        "pyinstaller --onefile app/main.py extra.py",
    ],
)
def test_pyinstaller_rejects_unapproved_or_ambiguous_arguments(
    tmp_path: Path, command: str,
) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    (project / "app").mkdir()
    (project / "app" / "main.py").write_text("pass\n", encoding="utf-8")
    workflow.write_text(f"steps:\n  - run: {command}\n", encoding="utf-8")

    assert workflow_import_roots(project, workflow) == []


def test_paths_must_remain_physically_contained_without_symlink_aliases(tmp_path: Path) -> None:
    project = tmp_path / "repository"
    workflow = project / ".github" / "workflows" / "build.yml"
    workflow.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "main.py").write_text("pass\n", encoding="utf-8")
    try:
        (project / "alias").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks are unavailable: {error}")
    workflow.write_text("steps:\n  - run: python alias/main.py\n", encoding="utf-8")

    assert workflow_import_roots(project, workflow) == []
