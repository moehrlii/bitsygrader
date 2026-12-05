from __future__ import annotations

import asyncio

from urllib.parse import unquote

import nbformat
import sqlalchemy
from tornado.httputil import HTTPFile

from bitsygrader.autograde.service import AutogradingService
from bitsygrader.core.models import (
    Assignment,
    CellSubmission,
    NotebookSubmission,
    Submission,
    User,
)
from bitsygrader.core.models.base import new_uuid
from bitsygrader.core.models.enum import SubmissionStatus
from bitsygrader.core.observability import capture_exception, set_span_attributes
from bitsygrader.core.storage import normalize_archive_relpath
from bitsygrader.core.utils import utc_now
from bitsygrader.repositories.submission import SubmissionRepository


class SubmissionService:
    def __init__(self, repo: SubmissionRepository, autograde_service: AutogradingService):
        self.repo = repo
        self.autograde_service = autograde_service

    @staticmethod
    def _deconstruct_submitted_notebooks_sync(
        assignment: Assignment,
        submission_id: str,
        notebooks: list[HTTPFile],
    ) -> tuple[list[NotebookSubmission], list[CellSubmission]]:
        notebook_files = {
            normalize_archive_relpath(unquote(nb.filename)): nb for nb in notebooks
        }
        notebook_submissions: list[NotebookSubmission] = []
        cell_submissions: list[CellSubmission] = []

        for assignment_notebook in assignment.notebooks:
            clean_expected = normalize_archive_relpath(assignment_notebook.name)
            if clean_expected not in notebook_files:
                continue
            notebook_file = notebook_files[clean_expected]

            try:
                body = notebook_file.body.decode("utf-8")
                nb = nbformat.reads(body, nbformat.current_nbformat)
                nbformat.validate(nb)
            except Exception as e:
                raise ValueError(
                    f"Invalid notebook file {assignment_notebook.name}: {e}"
                ) from e

            notebook_submission = NotebookSubmission(
                id=new_uuid(),
                submission_id=submission_id,
                notebook_id=assignment_notebook.id,
            )
            notebook_submissions.append(notebook_submission)

            cell_map = {cell.id: cell for cell in assignment_notebook.cells}

            for nb_cell in nb.cells:
                cell_id = getattr(nb_cell, "id", None)
                if not cell_id or cell_id not in cell_map:
                    continue

                orig_cell = cell_map[cell_id]
                is_grade = orig_cell.is_grade
                is_solution = orig_cell.is_solution
                is_locked = orig_cell.is_locked

                if not (
                    (is_grade and not is_solution)
                    or (is_locked and not is_grade and not is_solution)
                ):
                    cell_src = nb_cell.source
                    if isinstance(cell_src, list):
                        cell_src = "".join(cell_src)

                    cell_submissions.append(
                        CellSubmission(
                            id=new_uuid(),
                            notebook_submission_id=notebook_submission.id,
                            cell_id=cell_id,
                            submitted_source=cell_src,
                        )
                    )

        return notebook_submissions, cell_submissions

    def _persist_submission_and_archive_previous_sync(
        self,
        user_id: str,
        assignment_id: str,
        submission: Submission,
        notebook_submissions: list[NotebookSubmission],
        cell_submissions: list[CellSubmission],
    ) -> tuple[Submission, list[str]]:
        archived_ids: list[str] = []
        with self.repo.db_manager.get_session() as session:
            existing_rows = (
                session.query(Submission.id)
                .filter(
                    Submission.user_id == user_id,
                    Submission.assignment_id == assignment_id,
                    Submission.status != SubmissionStatus.ARCHIVED,
                )
                .all()
            )
            archived_ids = [row[0] for row in existing_rows]
            if archived_ids:
                session.query(Submission).filter(
                    Submission.id.in_(archived_ids)
                ).update(
                    {Submission.status: SubmissionStatus.ARCHIVED},
                    synchronize_session=False,
                )

            session.add(submission)
            session.add_all(notebook_submissions)
            session.add_all(cell_submissions)
            session.flush()

            loaded_submission = (
                session.query(Submission)
                .filter(Submission.id == submission.id)
                .options(
                    sqlalchemy.orm.joinedload(Submission.assignment),
                    sqlalchemy.orm.joinedload(Submission.notebook_submissions).joinedload(
                        NotebookSubmission.grades
                    ),
                    sqlalchemy.orm.joinedload(Submission.notebook_submissions).joinedload(
                        NotebookSubmission.cell_submissions
                    ),
                )
                .one()
            )
            _ = loaded_submission.total_score
            _ = loaded_submission.auto_score
            _ = loaded_submission.manual_score
            _ = loaded_submission.needs_manual_grading
            _ = loaded_submission.is_late
            session.expunge_all()
            return loaded_submission, archived_ids

    async def submit_assignment(
        self,
        assignment: Assignment,
        user: User,
        notebooks: list[HTTPFile],
    ) -> Submission:
        set_span_attributes(
            {
                "component": "submission_service",
                "submission.assignment_id": assignment.id,
                "submission.user_id": user.id,
                "submission.notebook_count": len(notebooks),
            }
        )

        submission = Submission(
            id=new_uuid(),
            assignment_id=assignment.id,
            user_id=user.id,
            status=SubmissionStatus.SUBMITTED,
            submitted_at=utc_now(),
        )
        set_span_attributes({"submission.id": submission.id})

        notebook_submissions, cell_submissions = await asyncio.to_thread(
            self._deconstruct_submitted_notebooks_sync,
            assignment,
            submission.id,
            notebooks,
        )

        try:
            loaded_submission, archived_ids = await self.repo.db_manager.run_async(
                self._persist_submission_and_archive_previous_sync,
                user.id,
                assignment.id,
                submission,
                notebook_submissions,
                cell_submissions,
            )
        except Exception as e:
            capture_exception(
                e,
                tags={
                    "component": "submission_service",
                    "stage": "persist_submission",
                },
                extra={
                    "assignment_id": assignment.id,
                    "user_id": user.id,
                },
            )
            raise ValueError(f"Failed to submit assignment: {e}") from e

        if archived_ids and self.autograde_service is not None:
            try:
                await self.autograde_service.queue.cancel_for_submissions(archived_ids)
            except Exception:
                pass

        if self.autograde_service is not None and self.autograde_service.enabled:
            try:
                job_id = await self.autograde_service.submit_for_grading(
                    assignment,
                    loaded_submission,
                )
                set_span_attributes({"submission.autograde.job_id": job_id})
            except Exception as e:
                capture_exception(
                    e,
                    tags={
                        "component": "submission_service",
                        "stage": "submit_for_grading",
                    },
                    extra={
                        "assignment_id": assignment.id,
                        "submission_id": loaded_submission.id,
                        "user_id": user.id,
                    },
                )
                raise ValueError(f"Failed to submit for autograding: {e}") from e

        return loaded_submission
