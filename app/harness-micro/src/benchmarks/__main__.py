"""Explicit single-run entry point for the direct benchmark."""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from benchmarks.config import load_config
from benchmarks.runners.analyzer_connector import AnalyzerConnector
from benchmarks.runners.run_benchmark import run_benchmark
from benchmarks.runners.run_configuration import resolve_run_configuration


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse diagnostics can echo arbitrary input values.
        self.exit(2, "Invalid benchmark arguments; see --help.\n")


async def _run(args: argparse.Namespace) -> Path:
    config = load_config(config_dir=args.config_dir)
    resolved = resolve_run_configuration(config, args.configuration_id)
    key = os.environ.get(resolved.api_key_env)
    if not key or not key.strip():
        raise ValueError("Missing analyzer credentials")
    async with AnalyzerConnector(resolved) as connector:
        return await run_benchmark(
            project_dir=args.project_dir, project_id=args.project_id, manifest_path=args.manifest,
            config=config, configuration_id=resolved.configuration_id, run_id=args.run_id,
            tenant_id=args.tenant_id, event_id=args.event_id, repeat=args.repeat,
            staging_directory=args.staging, runtime_directory=args.runtime, runs_root=args.runs,
            connector=connector, api_key=key,
        )


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="python -m benchmarks", description="Publish one direct benchmark run.",
                     allow_abbrev=False)
    parser.add_argument("command", choices=("run",))
    parser.add_argument("--live", action="store_true", required=True, help="authorize a live analyzer request")
    for option in ("config-dir", "project-dir", "manifest", "staging", "runtime", "runs"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    for option in ("configuration-id", "project-id", "run-id", "tenant-id", "event-id"):
        parser.add_argument(f"--{option}", required=True)
    parser.add_argument("--repeat", type=int, required=True, help="positive repeat index (not a run count)")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("repeat must be positive")
    try:
        path = asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("Benchmark interrupted.", file=sys.stderr)
        return 130
    except Exception:
        print("Benchmark could not complete; check the inputs and analyzer configuration.", file=sys.stderr)
        return 1
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
