from bitsygrader.schemas.course import CreateCourseRequest, UpdateCourseRequest

from ....core.utils.hub import HubApiClient
from ..schemas.base import LabAPIResponse


class LabCourseService:

    def __init__(self, hub_client: HubApiClient):
        self.hub_client = hub_client

    async def list_courses(self) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="GET",
                api_path="/courses",
                params={},
            )
            return LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.from_exception(e, "Failed to list courses")

    async def create_course(self, course_data: CreateCourseRequest) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="POST",
                api_path="/courses/create",
                data=course_data.model_dump(by_alias=True),
            )
            return LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.from_exception(e, "Failed to create course")

    async def delete_course(self, course_id: str) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="DELETE",
                api_path=f"/courses/{course_id}/delete",
            )
            return LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.from_exception(e, "Failed to delete course")

    async def update_course(self, course_id: str, course_data: UpdateCourseRequest) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="PATCH",
                api_path=f"/courses/{course_id}/update",
                data=course_data.model_dump(by_alias=True),
            )
            return LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.from_exception(e, "Failed to update course")
