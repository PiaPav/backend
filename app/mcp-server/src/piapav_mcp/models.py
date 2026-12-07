"""REST boundary models, kept independent from the Gateway package."""

from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field


ProjectId = Annotated[int, Field(gt=0, strict=True)]
ProjectName = Annotated[str, Field(min_length=1, max_length=250)]
RepositoryUrl = Annotated[str, Field(min_length=1, max_length=2048)]
BranchName = Annotated[str, Field(min_length=1, max_length=250)]


class AnalysisStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class GatewayProjectLite(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: ProjectId
    name: str
    repository_url: str
    branch: str
    status: AnalysisStatus


class GatewayProject(GatewayProjectLite):
    commit_sha: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


class GatewayProjectList(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    total: Annotated[int, Field(ge=0, strict=True)]
    data: list[GatewayProjectLite]


def analysis_data(project: GatewayProjectLite, poll_after_seconds: int) -> dict[str, Any]:
    data = project.model_dump(mode="json")
    data["project_id"] = data.pop("id")
    if project.status == AnalysisStatus.PENDING:
        data["poll_after_seconds"] = poll_after_seconds
    return data
