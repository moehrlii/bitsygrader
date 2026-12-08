import json

import nbformat
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from tornado import web
from tornado.iostream import StreamClosedError
from tornado.web import HTTPError

from ..core.auth import require_permission
from ..core.auth.decorators import _evaluate_permission_sync
from ..core.exceptions.database import DatabaseError
from ..core.storage import ArchiveAssetEntry, stream_assignment_bundle_tar_gz
from ..schemas.assignment import (
    AssignmentCreateRequest,
    AssignmentListResponse,
    AssignmentSchema,
)
from ..schemas.base import APIResponse, PermissionsSchema
from .base import BaseHandler


class AssignmentCreateHandler(BaseHandler):

    @web.authenticated
    @require_permission("assignment:create")
    async def post(self, course_id, auth_ctx=None):
        raw_user, user = await self.resolve_current_user()
        if not raw_user or not user:
            raise HTTPError(status_code=401, log_message="Unauthorized")

        try:
            meta_json = self.get_body_argument("metadata")
            meta = json.loads(meta_json)
            req_model = AssignmentCreateRequest.model_validate(meta)
        except Exception as e:
            raise HTTPError(status_code=400, log_message=f"Invalid request: {e}")

        notebooks = self.request.files.get("notebooks")
        if not notebooks:
            raise HTTPError(status_code=400, log_message="No notebook file provided")

        assets = self.request.files.get("assets")

        try:
            self.log.info(
                "Creating assignment for course %s with metadata: %s",
                course_id,
                req_model.model_dump(),
            )
            assignment = await self.assignment_service.create_assignment(
                req_model,
                course_id,
                notebooks,
                assets,
            )
        except ValueError as e:
            status_code = 409 if "already exists" in str(e).lower() else 400
            raise HTTPError(status_code=status_code, log_message=str(e))
        except IntegrityError:
            raise HTTPError(
                status_code=409,
                log_message="Assignment already exists or conflicts with existing data",
            )
        except DatabaseError as e:
            raise HTTPError(status_code=409, log_message=str(e))
        except Exception:
            raise HTTPError(status_code=500, log_message="Internal server error")

        resp_model = AssignmentSchema.model_validate(assignment)
        self.set_status(201)
        self.set_header("Content-Type", "application/json")
        self.write(APIResponse.success_response(resp_model).model_dump_json(by_alias=True))


class AssignmentListHandler(BaseHandler):

    @web.authenticated
    async def get(self, course_id):
        try:
            raw_user, user = await self.resolve_current_user()
            if not raw_user or not user:
                raise HTTPError(status_code=401, log_message="Unauthorized")

            items, permissions = await self.assignment_service.list_assignments_with_permissions(
                course_id,
                user,
            )

            response = AssignmentListResponse(
                assignments=items,
                permissions=PermissionsSchema.model_validate(permissions),
            )
            self.set_status(200)
            self.set_header("Content-Type", "application/json")
            self.write(APIResponse.success_response(response).model_dump_json(by_alias=True))
        except IntegrityError:
            raise HTTPError(status_code=409, log_message="Data conflict or constraint violation")
        except (SQLAlchemyError, DatabaseError):
            raise HTTPError(status_code=500, log_message="Internal server error")


class AssignmentFetchHandler(BaseHandler):

    @web.authenticated
    @require_permission("assignment:fetch")
    async def get(self, course_id, assignment_id, auth_ctx=None):
        raw_user, user = await self.resolve_current_user()
        if not raw_user or not user:
            raise HTTPError(status_code=401, log_message="Unauthorized")

        assignment = auth_ctx["assignment"]
        if not assignment or assignment.course_id != course_id:
            raise HTTPError(
                status_code=404,
                log_message="Assignment not found or does not belong to this course",
            )

        solution_param = self.get_argument("solution", default="false").lower()
        show_solution = solution_param == "true"

        if show_solution:
            allowed, err_code, err_reason, _ = await self.db_mgr.run_async(
                _evaluate_permission_sync,
                self.db_mgr,
                user,
                "assignment:fetch_solution",
                course_id,
                assignment_id,
            )
            if not allowed:
                raise HTTPError(
                    status_code=err_code or 403,
                    log_message=err_reason or "You do not have permission to view solutions",
                )

        try:
            notebooks, assets = await self.assignment_service.fetch_assignment(
                assignment,
                show_solution,
            )
        except PermissionError as e:
            raise HTTPError(status_code=403, log_message=str(e))

        # I'm sorry for this... Please forgive me. (╯°□°）╯︵ ┻━┻
        assignment_data = AssignmentSchema.model_validate(assignment).model_dump(mode="json")
        serialized_notebooks = [
            (name, nbformat.writes(nb)) for name, nb in notebooks
        ]
        archive_assets = [
            ArchiveAssetEntry(
                relative_path=asset.path,
                storage_key=asset.id,
                size=asset.size,
            )
            for asset in assets
        ]

        self.set_status(200)
        self.set_header("Content-Type", "application/gzip")
        self.set_header(
            "Content-Disposition",
            f'attachment; filename="assignment-{assignment.id}.tar.gz"',
        )

        try:
            async for chunk in stream_assignment_bundle_tar_gz(
                metadata=assignment_data,
                notebooks=serialized_notebooks,
                assets=archive_assets,
                storage=self.storage,
            ):
                self.write(chunk)
                await self.flush()
        except StreamClosedError:
            return

        await self.finish()


class AssignmentDeleteHandler(BaseHandler):

    @web.authenticated
    @require_permission("assignment:delete")
    async def delete(self, course_id, assignment_id, auth_ctx=None):
        try:
            raw_user, user = await self.resolve_current_user()
            if not raw_user or not user:
                raise HTTPError(status_code=401, log_message="Unauthorized")

            await self.assignment_service.delete_assignment(assignment_id, course_id)
            self.set_status(200)
            self.set_header("Content-Type", "application/json")
            self.write(
                APIResponse.success_response("Assignment deleted").model_dump_json(
                    by_alias=True
                )
            )
        except IntegrityError:
            raise HTTPError(
                status_code=409,
                log_message="Unable to delete assignment, data conflict",
            )
        except DatabaseError as e:
            code = 404 if "not found" in str(e).lower() else 500
            raise HTTPError(status_code=code, log_message=str(e))
        except SQLAlchemyError:
            raise HTTPError(status_code=500, log_message="Internal server error")
