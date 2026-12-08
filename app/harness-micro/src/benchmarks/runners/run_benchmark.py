"""Run one explicitly configured direct benchmark and publish its artifacts."""

from pathlib import Path

from benchmarks.artifacts import _inside, _tree_files, load_artifact_bundle, stage_artifact_bundle
from benchmarks.config import BenchmarkConfig
from benchmarks.project import load_project
from benchmarks.run_result import TransportEvidence, build_run_result
from benchmarks.run_store import _direct_run_target, save_direct_technical_run
from benchmarks.runners.analyzer_connector import AnalyzerConnector, analyzer_http_snapshot
from benchmarks.runners.direct_composition import _compose_direct
from benchmarks.runners.direct_input import DERIVED_SOURCE_INDEX_NAME, prepare_direct_input
from benchmarks.runners.direct_run import DirectRunSpec, execute_direct_run
from benchmarks.runners.response_collector import ResponseCollector
from benchmarks.runners.run_configuration import resolve_run_configuration
from benchmarks.runtime_telemetry import RuntimeRecorder
from llm_connector.interfaces.connector import LLMConnectorInterface


async def run_benchmark(
    *, project_dir: Path, manifest_path: Path, project_id: str,
    config: BenchmarkConfig, configuration_id: str,
    run_id: str, tenant_id: str, event_id: str, repeat: int,
    staging_directory: Path, runtime_directory: Path, runs_root: Path,
    connector: LLMConnectorInterface, api_key: str,
    collector: ResponseCollector | None = None,
) -> Path:
    """Return the persisted direct envelope path, not an in-memory run result.

    The caller owns the workspace: staging must be new, and runtime and runs
    directories must already exist. Preflight failures do not publish an
    envelope; successfully staged inputs can remain for the caller to clean up.
    The manifest has no project ID; the explicit ID binds to the card and the
    staged source tree is checked independently of the producer fingerprint.
    An opt-in collector is single-use, even if the run fails preflight or is
    cancelled. Its snapshot contains only session calls that returned.
    """
    if collector is not None:
        collector._claim()
    try:
        card = load_project(project_dir)
    except (OSError, ValueError):
        raise ValueError("invalid benchmark project card") from None
    try:
        bundle = load_artifact_bundle(manifest_path)
    except (OSError, ValueError):
        raise ValueError("invalid producer artifact manifest or artifacts") from None

    staging = Path(staging_directory).resolve()
    runtime = Path(runtime_directory).resolve()
    for candidate in (staging, runtime, Path(runs_root).resolve()):
        if any(_inside(candidate, root) for root in (card.project_dir, bundle.root)):
            raise ValueError("benchmark output must be outside the card and producer export")
    target = _direct_run_target(run_id, runs_root)
    derived = runtime / DERIVED_SOURCE_INDEX_NAME
    for left, right, names in (
        (staging, target, "staging directory and direct run target"),
        (staging, derived, "staging directory and derived source index"),
        (target, derived, "direct run target and derived source index"),
    ):
        if _inside(left, right) or _inside(right, left):
            raise ValueError(f"benchmark output paths overlap: {names}")
    if derived.exists() or derived.is_symlink():
        raise FileExistsError("derived source index already exists")
    try:
        staged = stage_artifact_bundle(bundle, staging_directory)
    except (OSError, ValueError):
        raise ValueError("could not stage producer artifacts") from None

    if project_id != card.project_id:
        raise ValueError("project_id does not match the benchmark card")
    card_source = card.project_dir / "project"
    try:
        expected = {p.relative_to(card_source).as_posix(): p for p in _tree_files(card_source)}
        actual = {p.relative_to(staged.source_root).as_posix(): p for p in _tree_files(staged.source_root)}
        same_paths = expected.keys() == actual.keys()
        same_bytes = same_paths and all(expected[p].read_bytes() == actual[p].read_bytes() for p in expected)
    except (OSError, ValueError):
        raise ValueError("could not compare staged sources with the benchmark card") from None
    if not same_paths:
        raise ValueError("staged source paths do not match the benchmark card")
    if not same_bytes:
        raise ValueError("staged source bytes do not match the benchmark card")

    try:
        resolved = resolve_run_configuration(config, configuration_id)
    except ValueError:
        raise ValueError("invalid or unknown benchmark configuration") from None
    if isinstance(connector, AnalyzerConnector):
        connector._validate_configuration(resolved)
    spec = DirectRunSpec(run_id, tenant_id, event_id, card.project_id, resolved.configuration_id,
                         resolved.configuration_sha256, staged.project_fingerprint, repeat)
    # Also validates the exact selected/required context profiles and source index.
    prepared = prepare_direct_input(staged, resolved, runtime_directory)
    runtime_trace = RuntimeRecorder(resolved.analyzer_model, resolved.tools, strict=True)
    composition = _compose_direct(resolved, connector=connector, collector=collector, runtime=runtime_trace)
    envelope = await execute_direct_run(
        spec, prepared, composition,
        _startup=lambda: composition.core.start(resolved.provider_url, api_key),
        _validate_started=(lambda: connector._validate_configuration(resolved))
        if isinstance(connector, AnalyzerConnector) else None,
    )
    if isinstance(connector, AnalyzerConnector):
        connector._validate_configuration(resolved)
    telemetry = runtime_trace.snapshot(envelope)
    http = analyzer_http_snapshot(connector)
    transport = TransportEvidence(provider_retries=http["http_retries"]) if http is not None else None
    result = build_run_result(card, resolved, envelope, telemetry, transport=transport, judge_config=config.judge)
    return save_direct_technical_run(envelope, runs_root, telemetry=telemetry, run_result=result)


__all__ = ["run_benchmark"]
