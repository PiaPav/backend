import asyncio
import json
import os
import shutil

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from artifact_storage import ArtifactDescriptor, InvalidArtifact, S3Store, SourceDescriptor, StorageUnavailable
from fastapi import HTTPException
from sqlalchemy import select

from database.base import DataBaseEntityNotExists
from database.projects import Project
from database.accounts import Account
from database.datamanager import DataManager
from exceptions.service_exception_models import NotFoundError, ErrorType
from infrastructure.git_repo_downloader import download_git_repo
from models.auth_context import AuthContext
from models.project_models import (
    ProjectData, ProjectCreateData, ProjectDataLite, ProjectListDataLite
)
from services.manage.broker_manager import broker_manager
from utils.logger import create_logger


log = create_logger("ProjectService")


def _upload_snapshot(source_path: Path, archive_path: Path, tenant_id: str,
                     correlation_id: str, commit_sha: str) -> SourceDescriptor:
    with ZipFile(archive_path, "w") as archive:
        for path in sorted(source_path.rglob("*")):
            if path.is_file():
                info = ZipInfo(path.relative_to(source_path).as_posix())
                info.compress_type = ZIP_DEFLATED
                with path.open("rb") as source, archive.open(info, "w") as destination:
                    shutil.copyfileobj(source, destination)

    store = S3Store.from_env()
    key = store.key(tenant_id, "sources", f"{correlation_id}.zip")
    stored = store.put(archive_path, key, content_type="application/zip")
    return SourceDescriptor(stored.uri, stored.sha256, stored.size_bytes, 1, commit_sha)


class ProjectService:

    @staticmethod
    async def create_project(user_data: AuthContext, create_data: ProjectCreateData) -> ProjectData:
        account = await Account.get_account_by_id(user_data.id)
        if account.monthly_token_limit is not None:
            from services.harness_log_service import HarnessLogService
            now = datetime.now(timezone.utc)
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = start.replace(year=start.year + (start.month == 12), month=1 if start.month == 12 else start.month + 1)
            async with DataManager.session() as session:
                unique_ids = (await session.execute(
                    select(Project.harness_unique_id).where(
                        Project.author_id == user_data.id, Project.harness_unique_id.is_not(None)
                    )
                )).scalars().all()
            usage = await HarnessLogService.account_usage(list(unique_ids), start, end)
            if sum(usage.values()) >= account.monthly_token_limit:
                raise HTTPException(status_code=429, detail="Monthly token limit reached")
        project = await Project.create_project(create_data=create_data, author_id=user_data.id,
                                               api_key_id=user_data.api_key_id)

        try:
            tenant_id = os.environ["TENANT_ID"]
            with TemporaryDirectory(prefix="gateway-source-") as temporary:
                root = Path(temporary)
                source_path = root / "source"
                commit_sha = await download_git_repo(
                    url=create_data.repository_url, branch=create_data.branch, path=source_path
                )
                source = await asyncio.to_thread(
                    _upload_snapshot, source_path, root / "source.zip",
                    tenant_id, project.correlation_id, commit_sha,
                )

            await Project.set_commit(project.id, commit_sha)

            event_id = str(uuid4())
            event = {
                "event_id": event_id,
                "event_type": "parser.start.v2",
                "schema_version": 2,
                "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "correlation_id": project.correlation_id,
                "causation_id": event_id,
                "tenant_id": tenant_id,
                "producer": {"service": "gateway", "version": "1"},
                "payload": {
                    "source": source.to_mapping(),
                    "requested_graph": {
                        "schema_version": 1,
                        "parser_semantics_version": 7
                    }
                }
            }

            await broker_manager.publish(routing_key="parser.start.v2", event=event)

            log.info(f"Заявка {project.id} отправлена на анализ")

        except Exception as e:
            log.exception(f"Ошибка отправки проекта {project.id}")
            await Project.set_failed(project.correlation_id, str(e))
            raise HTTPException(status_code=502, detail=f"Не удалось отправить проект {project.id}") from e

        return await ProjectService.get_project_by_id(user_data, project.id)

    @staticmethod
    async def get_project_by_id(user_data: AuthContext, project_id: int) -> ProjectData:
        try:
            project = await Project.get_project_by_id(project_id, user_data.id)

        except DataBaseEntityNotExists as e:
            raise NotFoundError(
                type=ErrorType.PROJECT_NO_RIGHT_OR_NOT_FOUND,
                message="Проект не найден или отсутствуют права доступа"
            ) from e

        data = ProjectData.model_validate(project)

        if project.result_descriptor is not None:
            try:
                data.result = await asyncio.to_thread(
                    ProjectService.read_result, project.result_descriptor, os.environ["TENANT_ID"],
                )
            except (InvalidArtifact, StorageUnavailable, OSError, ValueError) as error:
                log.exception("Ошибка чтения результата проекта %s", project_id)
                raise HTTPException(status_code=502, detail="Не удалось получить результат анализа") from error

        return data

    @staticmethod
    async def get_projects_by_account_id(user_data: AuthContext) -> ProjectListDataLite:
        total, projects = await Project.get_project_list_by_account_id(user_data.id)
        return ProjectListDataLite(
            total=total,
            data=[ProjectDataLite.model_validate(project) for project in projects]
        )

    @staticmethod
    def read_result(result_descriptor: dict, tenant_id: str) -> dict:
        descriptor = ArtifactDescriptor.from_mapping(result_descriptor)
        store = S3Store.from_env()
        store.validate_uri(descriptor.uri, tenant_id, "results")
        with TemporaryDirectory(prefix="gateway-result-") as temporary:
            path = Path(temporary) / "result.json"
            store.fetch(descriptor, path)
            result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            raise ValueError("Expected a JSON object in the analysis result")
        return result
