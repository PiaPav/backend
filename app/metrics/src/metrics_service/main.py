import asyncio
import logging
import os

from pathlib import Path
from tempfile import TemporaryDirectory

from artifact_storage import S3Store
from infrastructure.broker.manager import RabbitMQManager
from infrastructure.broker_adapters import (
    SyncPublisher,
    sync_consumer,
    declare_topology,
)

from .composition import build_s3_application
from .application.models import DeliveryContext


async def main():
    logging.basicConfig(level=logging.INFO)

    broker = RabbitMQManager(url=os.environ["RABBITMQ_URL"])

    await broker.connect(prefetch_count=1)

    try:
        await declare_topology(broker)

        tenant_id = os.environ["TENANT_ID"]
        store = S3Store.from_env()
        context = DeliveryContext(authorized_tenant_id=tenant_id)
        with TemporaryDirectory(prefix="metrics-staging-") as temporary:
            handler = build_s3_application(
                store=store, tenant_id=tenant_id, staging_root=Path(temporary),
                idempotency_database=Path("/state/metrics.db"), publisher=SyncPublisher(broker),
            )
            await broker.consume(
                queue_name="metrics.input.v2", routing_key="graph.ready.v2", handler=sync_consumer(handler, context),
            )
            logging.info("Metrics is ready")
            await asyncio.Event().wait()

    finally:
        await broker.close()


if __name__ == "__main__":
    asyncio.run(main())
