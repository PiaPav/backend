from typing import Annotated

from fastapi import APIRouter, Query, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from database.harness_datamanager import HarnessDataManager
from models.harness_log_models import LogFilters, RunFilters, HarnessLogListData, HarnessRunListData
from services.harness_log_service import HarnessLogService
from utils.logger import create_logger
from pathlib import Path
from fastapi.responses import FileResponse
from fastapi import Response
from models.harness_log_models import HarnessRawResponseData
from fastapi import Depends
from endpoints.dependencies.authentication import require_admin


log = create_logger("HarnessLogEndpoint")

router = APIRouter(prefix="/v1/admin/harness", tags=["Admin | Harness"], dependencies=[Depends(require_admin)])

page_router = APIRouter(tags=["Admin | Harness"])

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "harness_admin.html"


@router.get("/access")
async def check_admin_access(response: Response) -> dict[str, bool]:
    """Check administrator access independently of the optional harness database."""
    response.headers["Cache-Control"] = "no-store"
    return {"authorized": True}


@router.get("/logs", response_model=HarnessLogListData)
async def get_logs(filters: Annotated[LogFilters, Query()]) -> HarnessLogListData:
    if HarnessDataManager is None:
        raise HTTPException(status_code=503, detail="Harness database is not configured")

    try:
        return await HarnessLogService.get_logs(filters)
    except (SQLAlchemyError, OSError) as exc:
        log.error(f"Failed to retrieve harness logs: {exc}")
        raise HTTPException(status_code=503, detail="Harness database is unavailable") from exc


@router.get("/runs", response_model=HarnessRunListData)
async def get_runs(filters: Annotated[RunFilters, Query()]) -> HarnessRunListData:
    if HarnessDataManager is None:
        raise HTTPException(status_code=503, detail="Harness database is not configured")

    try:
        return await HarnessLogService.get_runs(filters)
    except (SQLAlchemyError, OSError) as exc:
        log.error(f"Failed to retrieve harness runs: {exc}")
        raise HTTPException(status_code=503, detail="Harness database is unavailable") from exc

@page_router.get("/admin/harness", include_in_schema=False)
async def harness_admin_page():
    return FileResponse(TEMPLATE_PATH, media_type="text/html", headers={"Cache-Control": "no-store"})

@router.get("/logs/{log_id}/raw", response_model=HarnessRawResponseData)
async def get_raw_response(log_id: int, response: Response) -> HarnessRawResponseData:
    if HarnessDataManager is None:
        raise HTTPException(status_code=503, detail="Harness database is not configured")

    try:
        result = await HarnessLogService.get_raw_response(log_id)
    except (SQLAlchemyError, OSError) as exc:
        log.error(f"Failed to retrieve raw response: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="Harness database is unavailable") from exc

    if result is None:
        raise HTTPException(status_code=404, detail="Log not found")

    response.headers["Cache-Control"] = "no-store"

    return result
