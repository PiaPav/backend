from contextlib import asynccontextmanager

from database.api_keys import ApiKey, ApiKeyProject
from database.datamanager import DataManager
from database.harness_datamanager import HarnessDataManager
from endpoints.auth_endpoints import router as AuthRouter
from endpoints.harness_log_endpoints import router as HarnessLogRouter, page_router as HarnessPageRouter
from endpoints.project_endpoints import router as ProjectRouter
from exceptions.service_exception_middleware import init_handlers
from fastapi import FastAPI
from services.manage.broker_manager import broker_manager

from infrastructure.broker_adapters import (
    declare_topology, consume_result, consume_error
)
from endpoints.api_key_endpoints import router as ApiKeyRouter


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await DataManager.init_models()

        await broker_manager.connect(prefetch_count=1)
        await declare_topology(broker_manager)

        await broker_manager.consume(
            queue_name="results", routing_key="harness.completed.v1", handler=consume_result
        )

        await broker_manager.consume(
            queue_name="errors", routing_key="*.failed.v1", handler=consume_error
        )

        yield

    finally:
        try:
            await broker_manager.close()
        finally:
            try:
                await DataManager.close()
            finally:
                if HarnessDataManager is not None:
                    await HarnessDataManager.close()


app = FastAPI(title="PiaPav", lifespan=lifespan)

app.include_router(AuthRouter)
app.include_router(ProjectRouter)
app.include_router(HarnessLogRouter)
app.include_router(HarnessPageRouter)
app.include_router(ApiKeyRouter)

init_handlers(app=app)


@app.get("/health")
async def health():
    return {"status": "ok"}
