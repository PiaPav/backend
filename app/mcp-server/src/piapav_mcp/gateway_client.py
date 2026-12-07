"""A thin HTTP boundary. POST is deliberately never retried."""

import json
from typing import Any, TypeVar

import httpx
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, SecretStr, ValidationError

from piapav_mcp.config import Settings
from piapav_mcp.models import GatewayProject, GatewayProjectList, analysis_data


ResponseModel = TypeVar("ResponseModel", bound=BaseModel)
UNKNOWN_START = (
    "The outcome of starting the analysis is unknown. Check list_analyses before starting again; "
    "an automatic retry could create a duplicate analysis."
)


class GatewayClient:
    def __init__(self, client: httpx.AsyncClient, settings: Settings):
        self.client = client
        self.settings = settings

    async def start_analysis(
        self, api_key: SecretStr, name: str, repository_url: str, branch: str,
    ) -> dict[str, Any]:
        project = await self._request(
            "POST", "/v1/project", api_key, GatewayProject,
            payload={"name": name, "repository_url": repository_url, "branch": branch},
        )
        return analysis_data(project, self.settings.poll_after_seconds)

    async def get_analysis(self, api_key: SecretStr, project_id: int) -> dict[str, Any]:
        project = await self._request("GET", f"/v1/project/{project_id}", api_key, GatewayProject)
        return analysis_data(project, self.settings.poll_after_seconds)

    async def list_analyses(self, api_key: SecretStr) -> dict[str, Any]:
        projects = await self._request("GET", "/v1/project", api_key, GatewayProjectList)
        return {
            "total": projects.total,
            "data": [analysis_data(project, self.settings.poll_after_seconds) for project in projects.data],
        }

    async def _request(
        self, method: str, path: str, api_key: SecretStr, model: type[ResponseModel],
        *, payload: dict[str, Any] | None = None,
    ) -> ResponseModel:
        starting = method == "POST"
        timeout = self.settings.start_timeout if starting else self.settings.request_timeout
        try:
            response = await self.client.request(
                method, self.settings.gateway_url + path,
                headers={"X-API-Key": api_key.get_secret_value()},
                json=payload, timeout=httpx.Timeout(timeout), follow_redirects=False,
            )
        except httpx.RequestError:
            message = UNKNOWN_START if starting else "Gateway is temporarily unavailable; retry the read later."
            raise ToolError(message) from None

        status = response.status_code
        if starting and status >= 500:
            raise ToolError(UNKNOWN_START) from None
        errors = {
            401: "Gateway API key is invalid, expired or revoked. Update the integration credentials.",
            403: "Access to this Gateway operation is denied.",
            404: "Analysis was not found or is not accessible to this account.",
            422: "Gateway rejected the analysis arguments.",
            429: "Gateway account limit has been reached. Do not retry the start automatically.",
        }
        if status in errors:
            raise ToolError(errors[status]) from None
        expected_status = 202 if starting else 200
        if status != expected_status:
            if starting and 200 <= status < 300:
                message = UNKNOWN_START
            elif 300 <= status < 400:
                message = "Gateway returned a redirect, which the adapter does not follow. Check PIAPAV_GATEWAY_URL."
            elif starting:
                message = "Gateway rejected the analysis request. Check the arguments and integration configuration."
            else:
                message = "Gateway could not return the analysis data. Retry the read later."
            raise ToolError(message) from None
        try:
            return model.model_validate(response.json())
        except (ValidationError, json.JSONDecodeError, UnicodeDecodeError):
            message = UNKNOWN_START if starting else "Gateway returned an invalid response."
            raise ToolError(message) from None
