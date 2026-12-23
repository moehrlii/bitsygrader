from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import and_, or_, update
from sqlalchemy.orm import Session, selectinload

from bitsygrader.autograde.worker import AutogradingJob
from bitsygrader.core.database.connection import DatabaseManager, run_in_db_thread
from bitsygrader.core.models import (
    Assignment,
    Grade,
    GradingJob,
    LTIGradeOutbox,
    Notebook,
    NotebookSubmission,
    Submission,
)
from bitsygrader.core.models.base import new_uuid
from bitsygrader.core.models.enum import (
    GradingJobStatus,
    LTIPassbackStatus,
    SubmissionStatus,
)
from bitsygrader.core.utils import utc_now


class DatabaseJobQueue:
    def __init__(
        self,
        db_mgr: DatabaseManager,
        *,
        lease_seconds: int = 300,
        max_attempts: int = 3,
        poll_interval: float = 1.0,
    ):
        self.db_mgr = db_mgr
        self.lease_seconds = max(5, int(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.poll_interval = max(0.05, float(poll_interval))
        self.log = logging.getLogger("DatabaseJobQueue")
        self._wakeup_event = asyncio.Event()
        self._instance_id = f"{socket.gethostname()}:{os.getpid()}"

    def owner_for_worker(self, worker_id: str) -> str:
        return f"{self._instance_id}:{worker_id}"

    def notify_local_workers(self) -> None:
        self._wakeup_event.set()

    async def wait_for_work(self, timeout: Optional[float] = None) -> None:
        wait_secs = self.poll_interval if timeout is None else timeout
        try:
            await asyncio.wait_for(self._wakeup_event.wait(), timeout=wait_secs)
            self._wakeup_event.clear()
        except asyncio.TimeoutError:
            pass

    @run_in_db_thread
    def _create_or_reset_job(self, submission_id: str, assignment_id: str) -> str:
        with self.db_mgr.get_session() as session:
            job = session.query(GradingJob).filter_by(submission_id=submission_id).first()
            if job is None:
                job = GradingJob(
                    id=new_uuid(),
                    submission_id=submission_id,
                    assignment_id=assignment_id,
                )
                session.add(job)

            job.status = GradingJobStatus.QUEUED
            job.attempts = 0
            job.max_attempts = self.max_attempts
            job.available_at = utc_now()
            job.last_error = None
            job.completed_at = None
            self._release_lease(job)
            return job.id

    async def enqueue_submission(self, submission_id: str, assignment_id: str) -> str:
        job_id = await self._create_or_reset_job(submission_id, assignment_id)
        self.notify_local_workers()
        return job_id

    @run_in_db_thread
    def cancel_for_submissions(self, submission_ids: list[str]) -> int:
        if not submission_ids:
            return 0
        with self.db_mgr.get_session() as session:
            stmt = (
                update(GradingJob)
                .where(
                    and_(
                        GradingJob.submission_id.in_(submission_ids),
                        GradingJob.status == GradingJobStatus.QUEUED,
                    )
                )
                .values(
                    status=GradingJobStatus.CANCELLED,
                    completed_at=utc_now(),
                    locked_by=None,
                    lease_expires_at=None,
                )
            )
            res = session.execute(stmt)
            return int(res.rowcount or 0)

    @run_in_db_thread
    def _requeue_orphans(self) -> int:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            # Submissions that never made it into the queue
            orphaned_subs = (
                session.query(Submission)
                .outerjoin(GradingJob, GradingJob.submission_id == Submission.id)
                .filter(
                    Submission.status == SubmissionStatus.SUBMITTED,
                    GradingJob.id.is_(None),
                )
                .all()
            )
            for sub in orphaned_subs:
                session.add(
                    GradingJob(
                        id=new_uuid(),
                        submission_id=sub.id,
                        assignment_id=sub.assignment_id,
                        max_attempts=self.max_attempts,
                        available_at=now,
                    )
                )

            return len(orphaned_subs) + self._reclaim_expired_leases(session, now)

    async def recover_orphaned_submissions(self) -> int:
        count = await self._requeue_orphans()
        if count > 0:
            self.notify_local_workers()
        return count

    @staticmethod
    def _release_lease(job: GradingJob) -> None:
        job.locked_by = None
        job.lease_expires_at = None

    def _finish(self, job: GradingJob, status: GradingJobStatus) -> None:
        job.status = status
        job.completed_at = utc_now()
        self._release_lease(job)

    def _reclaim_expired_leases(self, session: Session, now: datetime) -> int:
        expired_jobs = (
            session.query(GradingJob)
            .filter(
                GradingJob.status == GradingJobStatus.RUNNING,
                GradingJob.lease_expires_at.isnot(None),
                GradingJob.lease_expires_at <= now,
            )
            .all()
        )
        reclaimed = 0
        for job in expired_jobs:
            if job.attempts >= job.max_attempts:
                self._finish(job, GradingJobStatus.FAILED)
                job.last_error = (
                    job.last_error
                    or "Exceeded maximum attempts after worker lease expiration."
                )
            else:
                job.status = GradingJobStatus.QUEUED
                job.available_at = now
                self._release_lease(job)
                reclaimed += 1
        return reclaimed

    @run_in_db_thread
    def claim_next_job(self, worker_owner: str) -> Optional[AutogradingJob]:
        now = utc_now()
        lease_until = now + timedelta(seconds=self.lease_seconds)

        for _ in range(3):
            claimed_job_id: Optional[str] = None
            with self.db_mgr.get_session() as session:
                self._reclaim_expired_leases(session, now)

                is_postgres = session.bind is not None and session.bind.dialect.name == "postgresql"
                query = (
                    session.query(GradingJob)
                    .filter(
                        GradingJob.status == GradingJobStatus.QUEUED,
                        GradingJob.available_at <= now,
                    )
                    .order_by(GradingJob.created_at.asc())
                )

                if is_postgres:
                    candidate = query.with_for_update(skip_locked=True).first()
                    if candidate is None:
                        return None
                    candidate.status = GradingJobStatus.RUNNING
                    candidate.attempts = (candidate.attempts or 0) + 1
                    candidate.locked_by = worker_owner
                    candidate.started_at = now
                    candidate.lease_expires_at = lease_until
                    session.flush()
                    claimed_job_id = candidate.id
                else:
                    candidate_row = query.first()
                    if candidate_row is None:
                        return None
                    stmt = (
                        update(GradingJob)
                        .where(
                            and_(
                                GradingJob.id == candidate_row.id,
                                GradingJob.status == GradingJobStatus.QUEUED,
                            )
                        )
                        .values(
                            status=GradingJobStatus.RUNNING,
                            attempts=GradingJob.attempts + 1,
                            locked_by=worker_owner,
                            started_at=now,
                            lease_expires_at=lease_until,
                        )
                    )
                    res = session.execute(stmt)
                    if not res.rowcount:
                        # Claimed concurrently by another worker; retry
                        continue
                    claimed_job_id = candidate_row.id

            if claimed_job_id is not None:
                loaded = self._load_job(claimed_job_id)
                if loaded is not None:
                    return loaded
                # Underlying submission was archived or deleted; loop to next job
                continue

        return None

    def _load_job(self, job_id: str) -> Optional[AutogradingJob]:
        with self.db_mgr.get_session() as session:
            job_row = session.get(GradingJob, job_id)
            if job_row is None:
                return None

            submission = (
                session.query(Submission)
                .options(
                    selectinload(Submission.user),
                    selectinload(Submission.assignment),
                    selectinload(Submission.notebook_submissions).selectinload(
                        NotebookSubmission.cell_submissions
                    ),
                    selectinload(Submission.notebook_submissions).selectinload(
                        NotebookSubmission.grades
                    ),
                )
                .filter(Submission.id == job_row.submission_id)
                .first()
            )
            if submission is None or submission.status == SubmissionStatus.ARCHIVED:
                self._finish(job_row, GradingJobStatus.CANCELLED)
                return None

            assignment = (
                session.query(Assignment)
                .options(
                    selectinload(Assignment.course),
                    selectinload(Assignment.assets),
                    selectinload(Assignment.notebooks).selectinload(Notebook.cells),
                )
                .filter(Assignment.id == job_row.assignment_id)
                .first()
            )
            if assignment is None:
                self._finish(job_row, GradingJobStatus.CANCELLED)
                return None

            return AutogradingJob(
                submission.id,
                assignment,
                submission,
                job_id=job_id,
            )

    @run_in_db_thread
    def renew_lease(self, job_id: str, worker_owner: str) -> bool:
        now = utc_now()
        lease_until = now + timedelta(seconds=self.lease_seconds)
        with self.db_mgr.get_session() as session:
            stmt = (
                update(GradingJob)
                .where(
                    and_(
                        GradingJob.id == job_id,
                        GradingJob.status == GradingJobStatus.RUNNING,
                        GradingJob.locked_by == worker_owner,
                    )
                )
                .values(lease_expires_at=lease_until)
            )
            res = session.execute(stmt)
            return bool(res.rowcount and res.rowcount > 0)

    @run_in_db_thread
    def complete_job(
        self,
        job: AutogradingJob,
        worker_owner: str,
        *,
        stage_lti_outbox: bool = True,
    ) -> Optional[str]:
        """Store the grades and return the ID of the LTI outbox entry"""
        with self.db_mgr.get_session() as session:
            job_row = session.get(GradingJob, job.id)
            if job_row is not None:
                self._finish(job_row, GradingJobStatus.COMPLETED)
                job_row.last_error = None

            submission = (
                session.query(Submission)
                .options(
                    selectinload(Submission.user),
                    selectinload(Submission.notebook_submissions).selectinload(
                        NotebookSubmission.grades
                    ),
                )
                .filter(Submission.id == job.submission_id)
                .one()
            )

            nb_sub_ids = [ns.id for ns in submission.notebook_submissions]
            if nb_sub_ids:
                session.query(Grade).filter(
                    Grade.notebook_submission_id.in_(nb_sub_ids)
                ).delete(synchronize_session=False)
                session.flush()

            grades = [grade for cells in job.grades.values() for grade in cells.values()]
            session.add_all(grades)

            submission.status = SubmissionStatus.GRADED
            submission.graded_at = utc_now()
            submission.graded_by = "autograder"

            if stage_lti_outbox:
                return self._stage_lti_score(session, job.assignment, submission, grades)
            return None

    @staticmethod
    def _stage_lti_score(
        session: Session,
        assignment: Assignment,
        submission: Submission,
        grades: list[Grade],
    ) -> Optional[str]:
        user = submission.user
        if not (assignment.lti_id and assignment.course.lti_id and user.lms_user_id):
            return None

        achieved = sum(grade.final_score for grade in grades)
        max_possible = assignment.max_score

        entry = session.query(LTIGradeOutbox).filter_by(submission_id=submission.id).first()
        if entry is None:
            entry = LTIGradeOutbox(id=new_uuid(), submission_id=submission.id)
            session.add(entry)

        entry.lti_course_id = assignment.course.lti_id
        entry.lti_assignment_id = assignment.lti_id
        entry.lms_user_id = user.lms_user_id
        entry.score_given = min(max(achieved, 0.0), max_possible)
        entry.score_maximum = max_possible if max_possible > 0 else None
        entry.status = LTIPassbackStatus.PENDING
        entry.attempts = 0
        entry.next_attempt_at = utc_now()
        entry.last_error = None
        entry.delivered_at = None
        return entry.id

    @run_in_db_thread
    def _requeue_or_fail(self, job_id: str, error_msg: str) -> GradingJobStatus:
        with self.db_mgr.get_session() as session:
            job_row = session.get(GradingJob, job_id)
            if job_row is None:
                return GradingJobStatus.FAILED

            job_row.last_error = error_msg

            if job_row.attempts < job_row.max_attempts:
                backoff_seconds = min(60, 2 ** max(0, job_row.attempts - 1))
                job_row.status = GradingJobStatus.QUEUED
                job_row.available_at = utc_now() + timedelta(seconds=backoff_seconds)
                self._release_lease(job_row)
                return GradingJobStatus.QUEUED

            self._finish(job_row, GradingJobStatus.FAILED)
            return GradingJobStatus.FAILED

    async def fail_job(self, job_id: str, error_msg: str) -> GradingJobStatus:
        status = await self._requeue_or_fail(job_id, error_msg)
        if status == GradingJobStatus.QUEUED:
            self.notify_local_workers()
        return status

    @run_in_db_thread
    def _has_active_jobs(self) -> bool:
        with self.db_mgr.get_session() as session:
            return (
                session.query(GradingJob.id)
                .filter(
                    or_(
                        GradingJob.status == GradingJobStatus.QUEUED,
                        GradingJob.status == GradingJobStatus.RUNNING,
                    )
                )
                .first()
                is not None
            )

    async def wait_empty(self, timeout: float = 30.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while await self._has_active_jobs():
            if loop.time() >= deadline:
                raise asyncio.TimeoutError("Timed out waiting for grading queue to drain")
            await asyncio.sleep(0.05)
