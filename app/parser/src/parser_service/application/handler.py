"""Parser Service application handler for canonical graph artifacts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta, timezone
from typing import Mapping

from ..contracts import (EventEnvelope, Failure, GraphDescriptor, GraphReady, Producer,
                         SourceIndexDescriptor, from_mapping, to_mapping)
from ..contracts.commands import ParserStartV2
from ..contracts.events import GraphReadyV2
from .errors import ApplicationError, ArtifactConflictError, ErrorDisposition, IdempotencyPayloadConflictError
from .models import ClaimDisposition, DeliveryContext, DeliveryDecision, ProcessingState
from .ports import Clock, EventIdGenerator, EventPublisher, GraphArtifactStore, GraphStagingArea, GraphValidator, IdempotencyStore, ParserGateway, SourceResolver

import logging

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HandlerConfig:
    producer: Producer
    lease_duration: timedelta = timedelta(minutes=5)
    input_event_type: str = "parser.start.v1"


class ParserHandler:
    def __init__(self, *, config: HandlerConfig, clock: Clock, ids: EventIdGenerator,
                 publisher: EventPublisher, idempotency: IdempotencyStore,
                 sources: SourceResolver, staging: GraphStagingArea,
                 artifacts: GraphArtifactStore, parser: ParserGateway,
                 validator: GraphValidator) -> None:
        self._config, self._clock, self._ids = config, clock, ids
        self._publisher, self._idempotency = publisher, idempotency
        self._sources, self._staging, self._artifacts = sources, staging, artifacts
        self._parser, self._validator = parser, validator

    def __call__(self, wire: Mapping[str, object], context: DeliveryContext) -> DeliveryDecision:
        try:
            event = from_mapping(wire)
            if event.event_type != self._config.input_event_type:
                return DeliveryDecision.REJECT
            if event.tenant_id != context.authorized_tenant_id:
                return DeliveryDecision.REJECT
        except (TypeError, ValueError):
            return DeliveryDecision.REJECT
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            canonical = json.dumps(to_mapping(event), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            digest = hashlib.sha256(canonical).hexdigest()
            key = "parser:" + hashlib.sha256(f"parser\0{event.tenant_id}\0{event.event_id}".encode()).hexdigest()
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            token = self._ids.new_event_id()
            claimed = self._idempotency.claim(key, digest, token, self._clock.now() + self._config.lease_duration)
        except IdempotencyPayloadConflictError:
            return DeliveryDecision.REJECT
        except ApplicationError as error:
            return self._decision(error)
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            if claimed.record.payload_digest != digest:
                return DeliveryDecision.REJECT
            if claimed.disposition is ClaimDisposition.BUSY:
                logger.debug("Event %s is already claimed", event.event_id)
                return DeliveryDecision.RETRY
            if claimed.disposition is ClaimDisposition.EXISTING:
                if claimed.record.state in {ProcessingState.PUBLISHED, ProcessingState.FAILED_PUBLISHED}:
                    return DeliveryDecision.ACK
                self._publisher.publish(claimed.record.output_event)  # type: ignore[arg-type]
                self._idempotency.record_published(key, claimed.record.claim_token)
                return DeliveryDecision.ACK
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            payload = event.payload
            remote = isinstance(payload, ParserStartV2)
            artifact_key = "graph/" + hashlib.sha256(f"{event.tenant_id}\0{event.event_id}\0{digest}".encode()).hexdigest()
            source_index_key = artifact_key.replace("graph/", "source-index/", 1)
            with (self._sources.materialize(payload.source if remote else payload.source_uri) as source,
                  self._staging.create_target(artifact_key) as graph_target,
                  self._staging.create_target(source_index_key) as source_index_target):
                output, source_index_output = self._parser.parse(
                    source, graph_target, source_index_target
                )
                fingerprint = self._validator.validate(output)
                project_fingerprint = self._validator.validate_source_index(source_index_output)
                artifact_bytes = output.read_bytes()
                source_index_bytes = source_index_output.read_bytes()
                descriptor = self._artifacts.save(output, artifact_key)
                source_index_descriptor = self._artifacts.save(
                    source_index_output, source_index_key
                )
                if (descriptor.size_bytes != len(artifact_bytes)
                        or descriptor.sha256 != hashlib.sha256(artifact_bytes).hexdigest()
                        or source_index_descriptor.size_bytes != len(source_index_bytes)
                        or source_index_descriptor.sha256 != hashlib.sha256(source_index_bytes).hexdigest()):
                    raise ArtifactConflictError("Stored graph descriptor does not match canonical content")
            graph = GraphDescriptor(descriptor.uri, descriptor.sha256, descriptor.size_bytes, 1, 7, fingerprint)
            source_index = SourceIndexDescriptor(
                source_index_descriptor.uri, source_index_descriptor.sha256,
                source_index_descriptor.size_bytes, 1, project_fingerprint,
            )
            if remote:
                ready = self._envelope(event, "graph.ready.v2", GraphReadyV2(payload.source, graph, source_index), version=2)
            else:
                ready = self._envelope(event, "graph.ready.v1", GraphReady(payload.source_uri, graph, source_index))
        except ApplicationError as error:
            if error.disposition is not ErrorDisposition.FAILURE:
                return self._decision(error)
            return self._persist_failure(key, token, event, error)
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            self._idempotency.record_saved(key, token, ready)
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY
        try:
            self._publisher.publish(ready)
            self._idempotency.record_published(key, token)
            return DeliveryDecision.ACK
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY

    def _envelope(self, source: EventEnvelope, event_type: str, payload: object, *, version: int = 1) -> EventEnvelope:
        occurred_at = self._clock.now().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return EventEnvelope(self._ids.new_event_id(), event_type, version, occurred_at,
                             source.correlation_id, source.event_id, source.tenant_id, self._config.producer, payload)

    def _persist_failure(self, key: str, token: str, source: EventEnvelope, error: ApplicationError) -> DeliveryDecision:
        try:
            failure = self._envelope(source, "parser.failed.v1", Failure("parser", source.event_id, error.error_code, error.safe_message, False))
            self._idempotency.record_failure(key, token, failure)
            self._publisher.publish(failure)
            self._idempotency.record_published(key, token)
            return DeliveryDecision.ACK
        except Exception:
            logger.exception("Parser processing failed")
            return DeliveryDecision.RETRY

    @staticmethod
    def _decision(error: ApplicationError) -> DeliveryDecision:
        if error.disposition is ErrorDisposition.REJECT:
            return DeliveryDecision.REJECT
        if error.disposition is ErrorDisposition.FAILURE:
            return DeliveryDecision.ACK
        logger.exception("Parser processing failed")
        return DeliveryDecision.RETRY


__all__ = ["HandlerConfig", "ParserHandler"]
