from endpoints.dependencies.authentication import require_auth
from exceptions.service_exception_middleware import get_error_responses
from exceptions.service_exception_models import ErrorType
from fastapi import APIRouter, Depends, status
from models.auth_context import AuthContext
from models.project_models import ProjectData, ProjectCreateData, ProjectListDataLite
from services.project_service import ProjectService

router = APIRouter(prefix="/v1/project", tags=["Project"])


@router.post("", status_code=status.HTTP_202_ACCEPTED, response_model=ProjectData,
             responses=get_error_responses(ErrorType.INVALID_TOKEN, ErrorType.INVALID_API_KEY,
                                           ErrorType.AMBIGUOUS_AUTH))
async def create_project(data: ProjectCreateData, user: AuthContext = Depends(require_auth),
                         service: ProjectService = Depends()) -> ProjectData:
    return await service.create_project(user_data=user, create_data=data)


@router.get("/{project_id}", status_code=status.HTTP_200_OK, response_model=ProjectData,
            responses=get_error_responses(ErrorType.INVALID_TOKEN, ErrorType.INVALID_API_KEY, ErrorType.AMBIGUOUS_AUTH,
                                          ErrorType.PROJECT_NO_RIGHT_OR_NOT_FOUND))
async def get_project(project_id: int, user: AuthContext = Depends(require_auth),
                      service: ProjectService = Depends()) -> ProjectData:
    return await service.get_project_by_id(user_data=user, project_id=project_id)


@router.get("", status_code=status.HTTP_200_OK, response_model=ProjectListDataLite,
            responses=get_error_responses(ErrorType.INVALID_TOKEN, ErrorType.INVALID_API_KEY, ErrorType.AMBIGUOUS_AUTH))
async def get_projects_list(user: AuthContext = Depends(require_auth),
                            service: ProjectService = Depends()) -> ProjectListDataLite:
    return await service.get_projects_by_account_id(user_data=user)
