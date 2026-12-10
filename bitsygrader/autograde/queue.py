from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import timedelta
from typing import Optional

from sqlalchemy import and_, or_, update
from sqlalchemy.orm import selectinload

from bitsygrader.autograde.worker import AutogradingJob
from bitsygrader.core.database.connection import DatabaseManager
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


class JobQueue:
    """#! Legacy in-memory queue."""

    def __init__(self, max_size: int = 100):
        self.queue: asyncio.Queue[AutogradingJob] = asyncio.Queue(maxsize=max_size)
        self.log = logging.getLogger("JobQueue")

    async def add_job(self, job: AutogradingJob):
        await self.queue.put(job)
        self.log.debug("Added job %s. Queue size: %s", job.id, self.queue.qsize())

    async def get_job(self) -> AutogradingJob:
        job = await self.queue.get()
        self.log.debug("Retrieved job %s. Queue size: %s", job.id, self.queue.qsize())
        return job

    def task_done(self):
        self.queue.task_done()

    async def wait_empty(self):
        await self.queue.join()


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

    def _enqueue_sync(self, submission_id: str, assignment_id: str) -> str:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            existing = (
                session.query(GradingJob)
                .filter(GradingJob.submission_id == submission_id)
                .first()
            )
            if existing is not None:
                existing.status = GradingJobStatus.QUEUED
                existing.attempts = 0
                existing.max_attempts = self.max_attempts
                existing.locked_by = None
                existing.lease_expires_at = None
                existing.available_at = now
                existing.last_error = None
                existing.completed_at = None
                session.flush()
                return existing.id

            job_row = GradingJob(
                id=new_uuid(),
                submission_id=submission_id,
                assignment_id=assignment_id,
                status=GradingJobStatus.QUEUED,
                attempts=0,
                max_attempts=self.max_attempts,
                available_at=now,
            )
            session.add(job_row)
            session.flush()
            return job_row.id

    async def enqueue_submission(self, submission_id: str, assignment_id: str) -> str:
        job_id = await self.db_mgr.run_async(self._enqueue_sync, submission_id, assignment_id)
        self.notify_local_workers()
        return job_id

    def _cancel_for_submissions_sync(self, submission_ids: list[str]) -> int:
        if not submission_ids:
            return 0
        now = utc_now()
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
                    completed_at=now,
                    locked_by=None,
                    lease_expires_at=None,
                )
            )
            res = session.execute(stmt)
            return int(res.rowcount or 0)

    async def cancel_for_submissions(self, submission_ids: list[str]) -> int:
        return await self.db_mgr.run_async(self._cancel_for_submissions_sync, submission_ids)

    def _recover_orphaned_sync(self) -> int:
        now = utc_now()
        recovered = 0
        with self.db_mgr.get_session() as session:
            # 1. Enqueue any SUBMITTED submissions missing a GradingJob row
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
                        status=GradingJobStatus.QUEUED,
                        attempts=0,
                        max_attempts=self.max_attempts,
                        available_at=now,
                    )
                )
                recovered += 1

            # 2. Reclaim any stale RUNNING leases
            recovered += self._reclaim_expired_leases_in_session(session, now)

        return recovered

    async def recover_orphaned_submissions(self) -> int:
        count = await self.db_mgr.run_async(self._recover_orphaned_sync)
        if count > 0:
            self.notify_local_workers()
        return count

    @staticmethod
    def _reclaim_expired_leases_in_session(session, now) -> int:
        # Recheck expiry in the UPDATE, including when another replica renewed or
        # reclaimed the row while PostgreSQL was waiting for its lock.
        expired = (
            update(GradingJob)
            .where(
                GradingJob.status == GradingJobStatus.RUNNING,
                GradingJob.lease_expires_at <= now,
            )
            .values(locked_by=None, lease_expires_at=None)
        )
        session.execute(
            expired.where(GradingJob.attempts >= GradingJob.max_attempts).values(
                status=GradingJobStatus.FAILED,
                completed_at=now,
                last_error="Exceeded maximum attempts after worker lease expiration.",
            )
        )
        reclaimed = session.execute(
            expired.where(GradingJob.attempts < GradingJob.max_attempts).values(
                status=GradingJobStatus.QUEUED, available_at=now,
            )
        )
        return reclaimed.rowcount

    @staticmethod
    def _active_claim(job_id: str, claim_token: str, now):
        return and_(
            GradingJob.id == job_id,
            GradingJob.status == GradingJobStatus.RUNNING,
            GradingJob.locked_by == claim_token,
            GradingJob.lease_expires_at > now,
        )

    def _claim_next_job_sync(self, worker_owner: str) -> Optional[AutogradingJob]:
        now = utc_now()
        lease_until = now + timedelta(seconds=self.lease_seconds)

        for _ in range(3):
            # Keep the owner readable within locked_by VARCHAR(128), even on long hostnames.
            claim_token = f"{worker_owner[:95]}:{new_uuid()}"
            claimed_job_id: Optional[str] = None
            with self.db_mgr.get_session() as session:
                self._reclaim_expired_leases_in_session(session, now)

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
                    candidate.locked_by = claim_token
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
                            locked_by=claim_token,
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
                loaded = self._load_autograding_job_sync(claimed_job_id, claim_token)
                if loaded is not None:
                    return loaded
                # Underlying submission was archived or deleted; loop to next job
                continue

        return None

    def _load_autograding_job_sync(self, job_id: str, claim_token: str) -> Optional[AutogradingJob]:
        with self.db_mgr.get_session() as session:
            job_row = (
                session.query(GradingJob)
                .filter(self._active_claim(job_id, claim_token, utc_now()))
                .with_for_update()
                .first()
            )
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
                job_row.status = GradingJobStatus.CANCELLED
                job_row.completed_at = utc_now()
                job_row.locked_by = None
                job_row.lease_expires_at = None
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
                job_row.status = GradingJobStatus.CANCELLED
                job_row.completed_at = utc_now()
                job_row.locked_by = None
                job_row.lease_expires_at = None
                return None

            _ = assignment.course
            _ = list(assignment.assets)
            for nb in assignment.notebooks:
                _ = list(nb.cells)
            _ = submission.user
            for ns in submission.notebook_submissions:
                _ = list(ns.cell_submissions)
                _ = list(ns.grades)

            session.expunge_all()
            return AutogradingJob(
                submission.id,
                assignment,
                submission,
                job_id=job_id,
                claim_token=claim_token,
            )

    async def claim_next_job(self, worker_owner: str) -> Optional[AutogradingJob]:
        return await self.db_mgr.run_async(self._claim_next_job_sync, worker_owner)

    def _renew_lease_sync(self, job_id: str, claim_token: str) -> bool:
        now = utc_now()
        lease_until = now + timedelta(seconds=self.lease_seconds)
        with self.db_mgr.get_session() as session:
            stmt = (
                update(GradingJob)
                .where(self._active_claim(job_id, claim_token, now))
                .values(lease_expires_at=lease_until)
            )
            res = session.execute(stmt)
            return bool(res.rowcount and res.rowcount > 0)

    async def renew_lease(self, job_id: str, claim_token: str) -> bool:
        return await self.db_mgr.run_async(self._renew_lease_sync, job_id, claim_token)

    def _complete_job_sync(
        self,
        job: AutogradingJob,
        stage_lti_outbox: bool = True,
    ) -> Optional[str]:
        now = utc_now()
        outbox_id: Optional[str] = None

        with self.db_mgr.get_session() as session:
            # This conditional write owns the row until grades and the outbox commit.
            completed = session.execute(
                update(GradingJob)
                .where(self._active_claim(job.id, job.claim_token, now))
                .values(
                    status=GradingJobStatus.COMPLETED,
                    completed_at=now,
                    locked_by=None,
                    lease_expires_at=None,
                    last_error=None,
                )
            )
            if not completed.rowcount:
                self.log.info("Discarding result from expired or superseded claim for job %s", job.id)
                return None

            submission = (
                session.query(Submission)
                .options(
                    selectinload(Submission.user),
                    selectinload(Submission.notebook_submissions).selectinload(
                        NotebookSubmission.grades
                    ),
                )
                .filter(Submission.id == job.submission_id)
                .with_for_update()
                .one()
            )

            if submission.status == SubmissionStatus.ARCHIVED:
                session.get(GradingJob, job.id).status = GradingJobStatus.CANCELLED
                return None

            nb_sub_ids = [ns.id for ns in submission.notebook_submissions]
            if nb_sub_ids:
                session.query(Grade).filter(
                    Grade.notebook_submission_id.in_(nb_sub_ids)
                ).delete(synchronize_session=False)
                session.flush()

            new_grades: list[Grade] = []
            for _nb_sub_id, cells in job.grades.items():
                for _cell_id, grade in cells.items():
                    new_grades.append(grade)  # type: ignore[arg-type]

            if new_grades:
                session.add_all(new_grades)
                session.flush()

            submission.status = SubmissionStatus.GRADED
            submission.graded_at = now
            submission.graded_by = "autograder"

            if (
                stage_lti_outbox
                and job.assignment.lti_id
                and getattr(job.assignment, "course", None) is not None
                and job.assignment.course.lti_id
                and submission.user is not None
                and submission.user.lms_user_id
            ):
                achieved = sum(g.final_score for g in new_grades)
                max_possible = sum(
                    cell.max_score
                    for nb in job.assignment.notebooks
                    for cell in nb.cells
                    if cell.is_grade
                )
                if max_possible <= 0:
                    scaled_score = 0.0
                    score_max = None
                else:
                    remote_max = getattr(job.assignment, "score_maximum", None) or max_possible
                    proportion = min(max(achieved / max_possible, 0.0), 1.0)
                    scaled_score = proportion * remote_max
                    score_max = max_possible

                existing_outbox = (
                    session.query(LTIGradeOutbox)
                    .filter(LTIGradeOutbox.submission_id == submission.id)
                    .first()
                )
                if existing_outbox is not None:
                    existing_outbox.lti_course_id = job.assignment.course.lti_id
                    existing_outbox.lti_assignment_id = job.assignment.lti_id
                    existing_outbox.lms_user_id = submission.user.lms_user_id
                    existing_outbox.score_given = scaled_score
                    existing_outbox.score_maximum = score_max
                    existing_outbox.status = LTIPassbackStatus.PENDING
                    existing_outbox.attempts = 0
                    existing_outbox.next_attempt_at = now
                    existing_outbox.last_error = None
                    existing_outbox.delivered_at = None
                    outbox_id = existing_outbox.id
                else:
                    outbox = LTIGradeOutbox(
                        id=new_uuid(),
                        submission_id=submission.id,
                        lti_course_id=job.assignment.course.lti_id,
                        lti_assignment_id=job.assignment.lti_id,
                        lms_user_id=submission.user.lms_user_id,
                        score_given=scaled_score,
                        score_maximum=score_max,
                        status=LTIPassbackStatus.PENDING,
                        attempts=0,
                        next_attempt_at=now,
                    )
                    session.add(outbox)
                    session.flush()
                    outbox_id = outbox.id

        self.log.info("Submission %s graded and persisted by claim %s", job.submission_id, job.claim_token)
        return outbox_id

    async def complete_job(
        self,
        job: AutogradingJob,
        *,
        stage_lti_outbox: bool = True,
    ) -> Optional[str]:
        return await self.db_mgr.run_async(
            self._complete_job_sync,
            job,
            stage_lti_outbox,
        )

    def _fail_job_sync(
        self, job_id: str, claim_token: str, error_msg: str,
    ) -> Optional[GradingJobStatus]:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            claim = self._active_claim(job_id, claim_token, now)
            attempts = (
                session.query(GradingJob.attempts, GradingJob.max_attempts)
                .filter(claim)
                .first()
            )
            if attempts is None:
                self.log.info("Discarding failure from expired or superseded claim for job %s", job_id)
                return None

            stmt = update(GradingJob).where(claim).values(
                locked_by=None, lease_expires_at=None, last_error=error_msg,
            )
            attempt_count, max_attempts = attempts
            if attempt_count < max_attempts:
                backoff_seconds = min(60, 2 ** max(0, attempt_count - 1))
                status = GradingJobStatus.QUEUED
                stmt = stmt.values(status=status, available_at=now + timedelta(seconds=backoff_seconds))
            else:
                status = GradingJobStatus.FAILED
                stmt = stmt.values(status=status, completed_at=now)
            return status if session.execute(stmt).rowcount else None

    async def fail_job(
        self, job_id: str, claim_token: str, error_msg: str,
    ) -> Optional[GradingJobStatus]:
        status = await self.db_mgr.run_async(self._fail_job_sync, job_id, claim_token, error_msg)
        if status == GradingJobStatus.QUEUED:
            self.notify_local_workers()
        return status

    def _has_active_jobs_sync(self) -> bool:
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
        while await self.db_mgr.run_async(self._has_active_jobs_sync):
            if loop.time() >= deadline:
                raise asyncio.TimeoutError("Timed out waiting for grading queue to drain")
            await asyncio.sleep(0.05)
