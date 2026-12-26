"""Local-only validation of saved, unjudged Stage 3 bytes."""

import json
from pathlib import Path

import jsonschema
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def read_stage3_run(raw: bytes) -> dict:
    directory = Path(__file__).parent / "schemas"
    schema, decision = (json.loads((directory / name).read_bytes()) for name in
                        ("run_result.schema.json", "judge_result.schema.json"))
    registry = Registry().with_resources(
        (item["$id"], Resource.from_contents(item)) for item in (schema, decision))
    try:
        run = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(run, dict) or run.get("judge_evaluations") != [] or run.get("aggregated_evaluation") is not None:
            raise ValueError("embedded evaluations")
        json.dumps(run, allow_nan=False)
        jsonschema.Draft202012Validator(schema, registry=registry,
                                       format_checker=jsonschema.FormatChecker()).validate(run)
    except (ValueError, jsonschema.ValidationError, Unresolvable):
        raise ValueError("invalid Stage 3 run_result") from None
    return run
