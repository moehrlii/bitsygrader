from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

import nbformat

from ....core.storage import (
    ArchiveSecurityError,
    extract_assignment_bundle,
    normalize_archive_relpath,
    sanitize_relative_path,
)
from ....core.utils.hub import HubApiClient
from ....preprocessors.factory import ProcessorFactory
from ....schemas.assignment import AssignmentCreateRequest
from ..schemas.assignment import (
    AssignmentListData,
    FileReference,
    LabAssignmentCreateRequest,
    LabAssignmentGenerateRequest,
)
from ..schemas.base import LabAPIResponse


class LabAssignmentService:

    def __init__(self, hub_client: HubApiClient, workspace_root: Path | str | None = None):
        self.hub_client = hub_client
        self.workspace_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else Path(os.getcwd()).resolve()
        )

    def _resolve_workspace_path(self, rel_path: str | Path) -> Path:
        return sanitize_relative_path(self.workspace_root, rel_path)

    async def list_assignments(self, course_id: str) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="GET",
                api_path=f"/courses/{course_id}/assignments",
                params={},
            )
            resp = LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.error_response(f"Failed to list assignments: {e}")

        if not resp.success or not resp.data:
            return resp

        assignments_data = AssignmentListData.model_validate(resp.data)
        base = sanitize_relative_path(self.workspace_root, Path("courses") / course_id)

        for assignment in assignments_data.assignments:
            assignment_dir = sanitize_relative_path(base, assignment.id)
            fetched = await asyncio.to_thread(assignment_dir.is_dir)
            sub = assignment.submission

            if not fetched and not sub:
                status = "NOT_STARTED"
            elif fetched and not sub:
                status = "IN_PROGRESS"
            elif sub.status == "submitted":
                status = "SUBMITTED"
            elif sub.status == "graded":
                total_max_score = sum(nb.max_score for nb in assignment.notebooks)
                if sub.total_score == total_max_score or not assignment.allow_resubmission:
                    status = "COMPLETED"
                else:
                    status = "GRADED"
            else:
                status = "IN_PROGRESS"

            assignment.status = status

        resp.data = assignments_data.model_dump(by_alias=True)
        return resp

    async def fetch_assignment(
        self,
        course_id: str,
        assignment_id: str,
        solution: bool = False,
    ) -> LabAPIResponse:
        tmp_fd, tmp_archive_str = await asyncio.to_thread(
            tempfile.mkstemp,
            prefix="bitsygrader-fetch-",
            suffix=".tar.gz",
        )
        os.close(tmp_fd)
        tmp_archive = Path(tmp_archive_str)

        try:
            params = {"solution": "true"} if solution else {}
            await self.hub_client.download_hub_service_to_path(
                api_path=f"/courses/{course_id}/assignments/{assignment_id}/fetch",
                dest_path=tmp_archive,
                params=params,
            )

            base_dir = sanitize_relative_path(
                self.workspace_root,
                Path("courses") / course_id / assignment_id,
            )
            if solution:
                base_dir = base_dir / "solution"

            await extract_assignment_bundle(
                tmp_archive,
                base_dir,
                read_only=solution,
                skip_existing=solution,
            )
            return LabAPIResponse.success_response({})

        except Exception as e:
            logging.exception("Error fetching assignment: %s", e)
            return LabAPIResponse.error_response(f"Failed to fetch assignment: {str(e)}")
        finally:
            await asyncio.to_thread(tmp_archive.unlink, True)

    async def create_assignment(
        self,
        course_id: str,
        req_model: LabAssignmentCreateRequest,
    ) -> LabAPIResponse:
        try:
            metadata = AssignmentCreateRequest(
                name=req_model.name,
                description=req_model.description,
                due_date=req_model.due_date,
                visible=req_model.visible,
                allow_resubmission=req_model.allow_resubmission,
                allow_late_submission=req_model.allow_late_submission,
                show_solutions=req_model.show_solutions,
                lti_sync=req_model.lti_sync,
            )

            file_fields: list[tuple[str, str, Path, str]] = []

            for ref in req_model.notebooks:
                abs_p = self._resolve_workspace_path(ref.abs)
                rel_p = normalize_archive_relpath(ref.rel)
                if not await asyncio.to_thread(abs_p.is_file):
                    return LabAPIResponse.error_response(f"Notebook file does not exist: {abs_p}")
                file_fields.append(("notebooks", rel_p, abs_p, "application/x-ipynb+json"))

            for ref in req_model.assets:
                abs_p = self._resolve_workspace_path(ref.abs)
                rel_p = normalize_archive_relpath(ref.rel)
                if not await asyncio.to_thread(abs_p.is_file):
                    return LabAPIResponse.error_response(f"Asset file does not exist: {abs_p}")
                file_fields.append(("assets", rel_p, abs_p, "application/octet-stream"))

            text_fields = [
                ("metadata", metadata.model_dump_json(by_alias=True), "application/json"),
            ]

            payload = await self.hub_client.upload_hub_service_files(
                api_path=f"courses/{course_id}/assignments/create",
                file_fields=file_fields,
                text_fields=text_fields,
            )
            return LabAPIResponse.model_validate(payload)
        except ArchiveSecurityError as e:
            return LabAPIResponse.error_response(f"Unsafe file path: {e}")
        except Exception as e:
            return LabAPIResponse.error_response(f"Create failed: {e}")

    async def delete_assignment(self, course_id: str, assignment_id: str) -> LabAPIResponse:
        try:
            response = await self.hub_client.query_hub_service(
                method="DELETE",
                api_path=f"/courses/{course_id}/assignments/{assignment_id}/delete",
                params={},
            )
            return LabAPIResponse.model_validate(response)
        except Exception as e:
            return LabAPIResponse.error_response(f"Failed to delete assignment: {e}")

    def _generate_assignment_sync(self, req: LabAssignmentGenerateRequest) -> dict:
        tmp_root = self.workspace_root / "tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        base_dir = Path(tempfile.mkdtemp(prefix="bitsygrader-", dir=tmp_root))
        try:
            pipeline = ProcessorFactory.create_assignment_generation_pipeline(None)
            generated = []

            for ref in req.notebooks:
                rel_str = normalize_archive_relpath(ref.rel)
                abs_pth = self._resolve_workspace_path(ref.abs)
                if not abs_pth.is_file():
                    raise FileNotFoundError(f"Notebook file does not exist: {abs_pth}")

                nb = nbformat.read(str(abs_pth), nbformat.current_nbformat)
                processed_nb, _ = pipeline.process(nb, {})

                out_pth = sanitize_relative_path(base_dir, rel_str)
                out_pth.parent.mkdir(parents=True, exist_ok=True)
                with out_pth.open("w", encoding="utf-8") as fh:
                    nbformat.write(processed_nb, fh)
                try:
                    out_pth.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
                except OSError:
                    logging.warning("Failed to set read-only permissions for %s", out_pth)

                generated.append(
                    FileReference(rel=rel_str, abs=str(out_pth)).model_dump(by_alias=True)
                )

            for ref in req.assets:
                rel_str = normalize_archive_relpath(ref.rel)
                abs_pth = self._resolve_workspace_path(ref.abs)
                if not abs_pth.is_file():
                    raise FileNotFoundError(f"Asset file does not exist: {abs_pth}")

                out_pth = sanitize_relative_path(base_dir, rel_str)
                out_pth.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(abs_pth), str(out_pth))
                try:
                    out_pth.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
                except OSError:
                    logging.warning("Failed to set read-only permissions for %s", out_pth)

                generated.append(
                    FileReference(rel=rel_str, abs=str(out_pth)).model_dump(by_alias=True)
                )

            rel_base_dir = base_dir.relative_to(self.workspace_root)
            return {
                "base_dir": str(rel_base_dir),
                "files": generated,
            }
        except Exception:
            shutil.rmtree(str(base_dir), ignore_errors=True)
            raise

    async def generate_assignment(self, req: LabAssignmentGenerateRequest) -> LabAPIResponse:
        if not req.notebooks:
            return LabAPIResponse.error_response("No notebooks provided for generation")

        try:
            data = await asyncio.to_thread(self._generate_assignment_sync, req)
            return LabAPIResponse.success_response(data)
        except Exception as e:
            return LabAPIResponse.error_response(f"Failed to generate assignment: {str(e)}")


def _sanitize_path(base_dir: str | Path, user_input_path: str | Path) -> Path:
    return sanitize_relative_path(Path(base_dir), user_input_path)
