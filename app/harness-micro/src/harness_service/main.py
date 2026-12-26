import asyncio
import logging
import os

from artifact_storage import S3Store
from infrastructure.broker.manager import RabbitMQManager
from infrastructure.broker_adapters import (
    AsyncPublisher,
    HARNESS_INPUT_QUEUE,
    declare_topology,
)
from infrastructure.broker.interface import DeliveryDecision

from .composition import build_handler
from .harness_handler import METRICS_READY_EVENT, DeliveryContext, to_harness_event
from .local_adapters import InMemoryIdempotencyStore
from .s3_adapters import S3InputMaterializer, S3ResultStore
from utils.config import CONFIG


async def main(materializer, result_store, idempotency):
    logging.basicConfig(level=logging.INFO)

    broker = RabbitMQManager(url=os.environ["RABBITMQ_URL"])

    await broker.connect(prefetch_count=1)

    try:
        await declare_topology(broker)

        handler = await build_handler(
            llm_url=CONFIG.llm.url,
            llm_api_key=CONFIG.llm.apikey,
            materializer=materializer,
            result_store=result_store,
            idempotency=idempotency,
            publisher=AsyncPublisher(broker),
            concurrency=1,
        )

        context = DeliveryContext(authorized_tenant_id=os.environ["TENANT_ID"])

        async def consume(event):
            try:
                harness_event = to_harness_event(event)
            except (KeyError, TypeError, ValueError):
                logging.exception("Invalid metrics event")
                return DeliveryDecision.REJECT

            decision = await handler.handle(harness_event, context)

            return DeliveryDecision(decision.value)

        await broker.consume(queue_name=HARNESS_INPUT_QUEUE, routing_key=METRICS_READY_EVENT, handler=consume)

        logging.info("Harness is ready")

        await asyncio.Event().wait()

    finally:
        await broker.close()


if __name__ == "__main__":
    store = S3Store.from_env()
    asyncio.run(main(
        materializer=S3InputMaterializer(store),
        result_store=S3ResultStore(store),
        idempotency=InMemoryIdempotencyStore(),
    ))
