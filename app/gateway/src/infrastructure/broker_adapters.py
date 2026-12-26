import asyncio
import logging
import os

from artifact_storage import ArtifactDescriptor, InvalidArtifact, S3Store, StorageUnavailable

from database.projects import Project
from infrastructure.broker.interface import DeliveryDecision


log = logging.getLogger(__name__)


async def declare_topology(broker):
    bindings = (
        ("parser.input.v2", "parser.start.v2"),
        ("metrics.input.v2", "graph.ready.v2"),
        ("harness.input.v2", "metrics.ready.v2"),
        ("results", "harness.completed.v1"),
        ("errors", "*.failed.v1"),
    )

    for queue, routing_key in bindings:
        await broker.declare_queue(queue, routing_key)


async def consume_result(event: dict) -> DeliveryDecision:
    try:
        if (event["event_type"] != "harness.completed.v1"
                or type(event["schema_version"]) is not int or event["schema_version"] != 1):
            return DeliveryDecision.REJECT

        tenant_id = os.environ["TENANT_ID"]
        if event["tenant_id"] != tenant_id:
            return DeliveryDecision.REJECT

        correlation_id = event["correlation_id"]
        descriptor = ArtifactDescriptor.from_mapping(event["payload"]["result"])
        unique_id = event["payload"].get("unique_id")

        if not isinstance(correlation_id, str) or not correlation_id:
            return DeliveryDecision.REJECT
        if unique_id is not None and (type(unique_id) is not int or not -(2**63) <= unique_id < 2**63):
            return DeliveryDecision.REJECT
        await asyncio.to_thread(_validate_result_uri, descriptor.uri, tenant_id)
    except StorageUnavailable:
        return DeliveryDecision.RETRY
    except (InvalidArtifact, KeyError, TypeError, ValueError):
        return DeliveryDecision.REJECT

    updated = await Project.set_result(correlation_id, descriptor.to_mapping(), unique_id)

    if updated:
        log.info("Analysis completed: %s", correlation_id)
    else:
        log.warning("Unknown project: %s", correlation_id)

    return DeliveryDecision.ACK


def _validate_result_uri(uri: str, tenant_id: str) -> None:
    S3Store.from_env().validate_uri(uri, tenant_id, "results")


async def consume_error(event: dict) -> DeliveryDecision:
    try:
        if event["tenant_id"] != os.environ["TENANT_ID"]:
            return DeliveryDecision.REJECT

        correlation_id = event["correlation_id"]
        error = str(event["payload"])

        if not isinstance(correlation_id, str):
            return DeliveryDecision.REJECT

    except (KeyError, TypeError):
        return DeliveryDecision.REJECT

    await Project.set_failed(correlation_id, error)

    return DeliveryDecision.ACK
