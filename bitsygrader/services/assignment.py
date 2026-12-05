from __future__ import annotations

import asyncio
import copy
import json
import logging
from typing import Optional

from urllib.parse import unquote

import nbformat
from tornado.httputil import HTTPFile

from bitsygrader.repositories.submission import SubmissionRepository

from ..core.auth.decorators import permission_manager
from ..core.database.connection import DatabaseManager
from ..core.exceptions import DatabaseError
from ..core.models import AssignmentAsset
from ..core.models.base import new_uuid
from ..core.models.course import Assignment as AssignmentModel, Course
from ..core.models.enum import CellType
from ..core.models.notebook import Cell, Notebook
from ..core.models.user import User
from ..core.storage import StorageBackend, create_storage_backend, normalize_archive_relpath
from ..core.utils import utc_now
from ..core.utils.lti import LTIClient
from ..preprocessors.factory import ProcessorFactory
from ..repositories.asset import AssignmentAssetRepository
from ..repositories.assignment import AssignmentRepository
from ..schemas.assignment import (
    AssignmentCreateRequest,
    AssignmentListItemSchema,
    AssignmentSubmissionSchema,
    NotebookSchema,
)


class AssignmentService:
    def __init__(
        self,
        repo: AssignmentRepository,
        submission_repo: SubmissionRepository,
        asset_repo: AssignmentAssetRepository,
        db_mgr: DatabaseManager,
        lti_client: Optional[LTIClient] = None,
        storage: Optional[StorageBackend] = None,
    ):
        self.repo = repo
        self.sub_repo = submission_repo
        self.asset_repo = asset_repo
        self.db_mgr = db_mgr
        self.lti_client = lti_client
        self.storage = storage or (
            create_storage_backend(db_mgr.config)
            if db_mgr.config is not None
            else None
        )
        self.log = logging.getLogger(__name__)

    @staticmethod
    def _parse_and_deconstruct_notebooks_sync(
        assignment_id: str,
        notebooks: list[HTTPFile],
    ) -> tuple[list[Notebook], list[Cell]]:
        notebook_models: list[Notebook] = []
        cell_models: list[Cell] = []
        now = utc_now()

        for nb_idx, notebook in enumerate(notebooks):
            clean_filename = normalize_archive_relpath(unquote(notebook.filename))
            content = notebook.body.decode("utf-8")
            try:
                nb = nbformat.reads(content, nbformat.current_nbformat)
                nbformat.validate(nb)
            except Exception as e:
                raise ValueError(f"Invalid notebook file '{clean_filename}': {e}") from e

            if not nb.cells:
                raise ValueError("Notebook must contain at least one cell.")

            kernelspec = nb.get("metadata", {}).get("kernelspec", {})

            try:
                pipeline = ProcessorFactory.create_assignment_generation_pipeline()
                student_nb, _ = pipeline.process(copy.deepcopy(nb), {})
            except Exception as e:
                raise ValueError(f"Failed to process notebook '{clean_filename}': {e}") from e

            nb_model = Notebook(
                id=new_uuid(),
                assignment_id=assignment_id,
                name=clean_filename,
                idx=nb_idx,
                kernelspec=json.dumps(kernelspec),
                created_at=now,
            )

            for cell_idx, nb_cell in enumerate(nb.cells):
                student_cell = (
                    student_nb["cells"][cell_idx]
                    if cell_idx < len(student_nb["cells"])
                    else None
                )
                if hasattr(nb_cell, "metadata"):
                    cell_meta = (
                        student_cell.metadata.copy()
                        if (student_cell is not None and hasattr(student_cell, "metadata"))
                        else {}
                    )
                    cell_meta.pop("nbgrader", None)
                    nbgrader_meta = nb_cell.metadata.get("nbgrader", {})
                else:
                    cell_meta = {}
                    nbgrader_meta = {}

                cell_type = (
                    CellType.CODE if nb_cell.cell_type == "code" else CellType.MARKDOWN
                )
                cell_src = nb_cell.source
                cell_id = new_uuid()

                is_grade = nbgrader_meta.get("grade", False)
                is_solution = nbgrader_meta.get("solution", False)
                is_locked = nbgrader_meta.get("locked", False)
                is_task = nbgrader_meta.get("task", False)
                max_score = float(nbgrader_meta.get("points", 0.0)) if is_grade else 0.0
                cell_name = nbgrader_meta.get("grade_id", None)

                if isinstance(cell_src, list):
                    cell_src = "".join(cell_src)
                else:
                    cell_src = cell_src or ""

                student_src = cell_src
                if student_cell is not None:
                    student_src_raw = (
                        student_cell.source
                        if hasattr(student_cell, "source")
                        else student_cell.get("source", "")
                    )
                    if isinstance(student_src_raw, list):
                        student_src = "".join(student_src_raw)
                    else:
                        student_src = student_src_raw or ""

                cell_models.append(
                    Cell(
                        id=cell_id,
                        notebook_id=nb_model.id,
                        name=cell_name,
                        idx=cell_idx,
                        cell_type=cell_type,
                        source=cell_src,
                        source_student=student_src,
                        is_grade=is_grade,
                        is_solution=is_solution,
                        is_locked=is_locked,
                        is_task=is_task,
                        max_score=max_score,
                        created_at=now,
                        meta=json.dumps(cell_meta),
                    )
                )
            notebook_models.append(nb_model)

        return notebook_models, cell_models

    def _check_assignment_create_preconditions_sync(
        self,
        course_id: str,
        name: str,
    ) -> Course:
        with self.db_mgr.get_session() as sess:
            course = sess.get(Course, course_id)
            if not course:
                raise ValueError(f"Course with id '{course_id}' not found.")
            existing = (
                sess.query(AssignmentModel)
                .filter_by(course_id=course_id, name=name)
                .first()
            )
            if existing:
                raise ValueError(f"Assignment with label '{name}' already exists.")
            sess.expunge(course)
            return course

    def _persist_assignment_graph_sync(
        self,
        assignment: AssignmentModel,
        notebook_models: list[Notebook],
        cell_models: list[Cell],
        asset_models: list[AssignmentAsset],
    ) -> AssignmentModel:
        with self.db_mgr.get_session() as sess:
            sess.add(assignment)
            sess.add_all(notebook_models)
            sess.add_all(cell_models)
            sess.add_all(asset_models)
            sess.flush()
            sess.refresh(assignment)
            sess.expunge(assignment)
            return assignment

    async def create_assignment(
        self,
        req_model: AssignmentCreateRequest,
        course_id: str,
        notebooks: list[HTTPFile],
        assets: Optional[list[HTTPFile]] = None,
    ) -> AssignmentModel:
        course = await self.db_mgr.run_async(
            self._check_assignment_create_preconditions_sync,
            course_id,
            req_model.name,
        )

        now = utc_now()
        assignment = AssignmentModel(
            id=new_uuid(),
            course_id=course_id,
            name=req_model.name,
            description=req_model.description,
            due_date=req_model.due_date,
            visible=req_model.visible,
            allow_resubmission=req_model.allow_resubmission,
            allow_late_submission=req_model.allow_late_submission,
            show_solutions=req_model.show_solutions,
            created_at=now,
        )

        notebook_models, cell_models = await asyncio.to_thread(
            self._parse_and_deconstruct_notebooks_sync,
            assignment.id,
            notebooks,
        )

        asset_models: list[AssignmentAsset] = []
        uploaded_keys: list[str] = []

        try:
            if assets and self.storage is not None:
                for asset in assets:
                    clean_asset_path = normalize_archive_relpath(unquote(asset.filename))
                    file_uuid = new_uuid()
                    written = await self.storage.put_bytes(file_uuid, asset.body)
                    uploaded_keys.append(file_uuid)

                    asset_models.append(
                        AssignmentAsset(
                            id=file_uuid,
                            assignment_id=assignment.id,
                            path=clean_asset_path,
                            size=written,
                            created_at=now,
                        )
                    )

            if req_model.lti_sync:
                if self.lti_client is None:
                    raise ValueError("LTI synchronization requested, but LTI client is not configured.")
                if not course.lti_id:
                    raise ValueError(f"Course '{course_id}' has no LTI ID configured.")

                score_maximum = sum(
                    cell.max_score for cell in cell_models if cell.is_grade
                )
                lti_assignment = await self.lti_client.create_assignment(
                    course.lti_id,
                    assignment.name,
                    score_maximum=score_maximum,
                    tag=assignment.id,
                )
                assignment.lti_id = lti_assignment.id

            return await self.db_mgr.run_async(
                self._persist_assignment_graph_sync,
                assignment,
                notebook_models,
                cell_models,
                asset_models,
            )
        except Exception:
            if uploaded_keys and self.storage is not None:
                try:
                    await self.storage.delete_many(uploaded_keys)
                except Exception as cleanup_err:
                    self.log.warning(
                        "Failed to roll back %s uploaded assets after assignment create failure: %s",
                        len(uploaded_keys),
                        cleanup_err,
                    )
            raise

    @staticmethod
    def _reconstruct_notebooks_sync(
        assignment: AssignmentModel,
        solution: bool = False,
    ) -> list[tuple[str, nbformat.NotebookNode]]:
        notebooks = []
        for notebook in assignment.notebooks:
            nb = nbformat.v4.new_notebook()

            if notebook.kernelspec:
                try:
                    kernelspec = json.loads(notebook.kernelspec)
                    if isinstance(kernelspec, dict):
                        nb.metadata.kernelspec = kernelspec
                except (json.JSONDecodeError, TypeError):
                    pass

            sorted_cells = sorted(notebook.cells, key=lambda c: c.idx)
            nb.cells = []
            for cell in sorted_cells:
                src = cell.source if solution else cell.source_student

                if cell.cell_type == CellType.CODE:
                    nb_cell = nbformat.v4.new_code_cell(src or "")
                elif cell.cell_type == CellType.MARKDOWN:
                    nb_cell = nbformat.v4.new_markdown_cell(src or "")
                else:
                    nb_cell = nbformat.v4.new_code_cell(src or "")

                metadata = {}
                if cell.meta:
                    try:
                        metadata = (
                            json.loads(cell.meta)
                            if isinstance(cell.meta, str)
                            else cell.meta
                        )
                    except json.JSONDecodeError:
                        metadata = {}

                if not isinstance(metadata, dict):
                    metadata = {}

                if cell.is_grade or cell.is_solution or cell.is_task or cell.is_locked:
                    metadata["nbgrader"] = {
                        "schema_version": 3,
                        "grade": cell.is_grade,
                        "solution": cell.is_solution,
                        "locked": cell.is_locked,
                        "task": cell.is_task,
                        "points": cell.max_score,
                        "grade_id": cell.name or cell.id,
                    }

                nb_cell.metadata = metadata
                nb_cell.id = cell.id
                nb.cells.append(nb_cell)

            notebooks.append((notebook.name, nb))
        return notebooks

    async def fetch_assignment(self, assignment: AssignmentModel, solution: bool = False):
        notebooks = await asyncio.to_thread(
            self._reconstruct_notebooks_sync,
            assignment,
            solution,
        )
        if getattr(assignment, "assets", None) is not None:
            assets = list(assignment.assets)
        else:
            assets = await self.db_mgr.run_async(
                self.asset_repo.list_by_assignment,
                assignment.id,
            )
        return notebooks, assets

    def _list_assignments_with_permissions_sync(
        self,
        course_id: str,
        user: User,
    ) -> tuple[list[AssignmentListItemSchema], dict]:
        assignments = self.repo.get_by_course(course_id)
        visible_assignments: list[AssignmentModel] = []
        enrollment = next(
            (
                e
                for e in user.enrollments
                if e.course_id == course_id and getattr(e, "active", True)
            ),
            None,
        )

        for assignment in assignments:
            ctx = {
                "assignment": assignment,
                "course": assignment.course,
                "enrollment": enrollment,
            }
            if permission_manager.check(user, "assignment:view", ctx):
                visible_assignments.append(assignment)

        ids = [a.id for a in visible_assignments]
        subs = (
            self.sub_repo.list_for_user_and_assignments(user.id, ids)
            if ids
            else []
        )
        sub_map = {s.assignment_id: s for s in subs}

        items: list[AssignmentListItemSchema] = []
        for a in visible_assignments:
            notebooks = [
                NotebookSchema(
                    id=nb.id,
                    name=nb.name,
                    idx=nb.idx,
                    max_score=nb.max_score,
                )
                for nb in a.notebooks
            ]

            s = sub_map.get(a.id)
            sub = (
                AssignmentSubmissionSchema(
                    id=s.id,
                    submitted_at=s.submitted_at,
                    status=s.status.value if hasattr(s.status, "value") else str(s.status),
                    is_late=s.is_late,
                    total_score=s.total_score,
                    auto_score=s.auto_score,
                    manual_score=s.manual_score,
                    needs_manual_grading=s.needs_manual_grading,
                    graded_at=s.graded_at,
                    graded_by=s.graded_by,
                )
                if s
                else None
            )

            items.append(
                AssignmentListItemSchema(
                    id=a.id,
                    name=a.name,
                    description=a.description,
                    due_date=a.due_date,
                    visible=a.visible,
                    created_at=a.created_at,
                    allow_resubmission=a.allow_resubmission,
                    notebooks=notebooks,
                    submission=sub,
                )
            )

        with self.db_mgr.get_session() as sess:
            permissions = permission_manager.get_all_permissions(
                user,
                sess,
                resources={"assignment": visible_assignments},
            )

        return items, permissions

    async def list_assignments_with_permissions(
        self,
        course_id: str,
        user: User,
    ) -> tuple[list[AssignmentListItemSchema], dict]:
        return await self.db_mgr.run_async(
            self._list_assignments_with_permissions_sync,
            course_id,
            user,
        )

    def _delete_assignment_and_collect_assets_sync(
        self,
        assignment_id: str,
        course_id: str,
    ) -> tuple[list[str], Optional[str], Optional[str]]:
        with self.db_mgr.get_session() as session:
            existing = session.get(AssignmentModel, assignment_id)
            if not existing or existing.course_id != course_id:
                raise DatabaseError(f"Assignment with id '{assignment_id}' not found.")

            asset_keys = [
                row[0]
                for row in session.query(AssignmentAsset.id)
                .filter_by(assignment_id=assignment_id)
                .all()
            ]
            course_lti_id = existing.course.lti_id if existing.course else None
            assignment_lti_id = existing.lti_id
            session.delete(existing)
            return asset_keys, course_lti_id, assignment_lti_id

    async def delete_assignment(self, assignment_id: str, course_id: str) -> None:
        asset_keys, course_lti_id, assignment_lti_id = await self.db_mgr.run_async(
            self._delete_assignment_and_collect_assets_sync,
            assignment_id,
            course_id,
        )

        if asset_keys and self.storage is not None:
            try:
                await self.storage.delete_many(asset_keys)
            except Exception as e:
                self.log.warning(
                    "Deleted assignment %s but failed to remove %s stored assets: %s",
                    assignment_id,
                    len(asset_keys),
                    e,
                )

        if assignment_lti_id and course_lti_id and self.lti_client is not None:
            try:
                await self.lti_client.delete_assignment(course_lti_id, assignment_lti_id)
            except Exception as e:
                self.log.warning(
                    "Deleted assignment %s locally, but LTI lineitem deletion failed: %s",
                    assignment_id,
                    e,
                )
