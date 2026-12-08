from __future__ import annotations

import asyncio
import importlib
import logging
from datetime import timedelta
from typing import List, Optional

from bitsygrader.autograde.queue import DatabaseJobQueue
from bitsygrader.autograde.worker import AutogradingJob, AutogradingWorker
from bitsygrader.config.config import BitsyGraderConfig
from bitsygrader.core.database.connection import DatabaseManager
from bitsygrader.core.database.locks import DistributedLockManager
from bitsygrader.core.models import Assignment, LTIGradeOutbox, Submission
from bitsygrader.core.models.enum import LTIPassbackStatus
from bitsygrader.core.observability import capture_exception, set_span_attributes
from bitsygrader.core.storage import StorageBackend, create_storage_backend
from bitsygrader.core.utils import utc_now
from bitsygrader.core.utils.lti import LTIClient


class AutogradingService:

    LTI_OUTBOX_MAX_ATTEMPTS = 8

    def __init__(
        self,
        config: BitsyGraderConfig,
        db_mgr: DatabaseManager,
        lti_client: Optional[LTIClient] = None,
        storage: Optional[StorageBackend] = None,
    ):
        self.config = config
        self.db_mgr = db_mgr
        self.lti_client = lti_client
        self.storage = storage or create_storage_backend(config)
        self.lock_mgr = DistributedLockManager(db_mgr)
        self.log = logging.getLogger(__name__)

        self.queue = DatabaseJobQueue(
            db_mgr,
            lease_seconds=self.config.autograde.lease_seconds,
            max_attempts=self.config.autograde.max_attempts,
            poll_interval=self.config.autograde.poll_interval,
        )

        self.workers: List[AutogradingWorker] = []
        executor_class_path = (self.config.autograde.executor_class or "").strip()
        worker_count = max(0, int(self.config.autograde.workers or 0))
        self.enabled = bool(self.config.autograde.enabled or executor_class_path)

        if self.enabled and worker_count > 0:
            if not executor_class_path:
                raise ValueError("No executor_class specified in AutogradeConfig")

            try:
                module_name, class_name = executor_class_path.rsplit(".", 1)
                module = importlib.import_module(module_name)
                executor_class = getattr(module, class_name)
            except Exception as e:
                self.log.error("Failed to load executor class '%s': %s", executor_class_path, e)
                capture_exception(
                    e,
                    tags={
                        "component": "autograde_service",
                        "stage": "load_executor",
                    },
                    extra={
                        "executor_path": executor_class_path,
                    },
                )
                raise

            for i in range(worker_count):
                executor = executor_class(parent=self.config)
                worker = AutogradingWorker(
                    f"worker-{i}",
                    executor,
                    storage=self.storage,
                )
                self.workers.append(worker)

        self.running = False
        self.worker_tasks: list[asyncio.Task] = []

        set_span_attributes(
            {
                "component": "autograde_service",
                "autograde.worker.count": len(self.workers),
                "autograde.executor_class": executor_class_path,
            }
        )

    async def start(self) -> None:
        if self.running or not self.enabled:
            return

        self.running = True
        set_span_attributes(
            {"component": "autograde_service", "autograde.service.running": True}
        )

        try:
            recovered = await self.queue.recover_orphaned_submissions()
            if recovered:
                self.log.info("Recovered %s pending/stale grading jobs on startup", recovered)
        except Exception as e:
            self.log.warning("Failed to recover orphaned submissions on startup: %s", e)

        self.worker_tasks = [
            asyncio.create_task(self._worker_loop(worker)) for worker in self.workers
        ]

    async def stop(self) -> None:
        if not self.running:
            return

        self.running = False
        self.queue.notify_local_workers()
        self.log.info("Stopping autograding service")
        set_span_attributes(
            {"component": "autograde_service", "autograde.service.running": False}
        )

        for task in self.worker_tasks:
            task.cancel()

        if self.worker_tasks:
            await asyncio.gather(*self.worker_tasks, return_exceptions=True)

        self.worker_tasks = []

    async def _lease_heartbeat_loop(self, job_id: str, worker_owner: str) -> None:
        interval = max(1.0, self.queue.lease_seconds / 3.0)
        try:
            while self.running:
                await asyncio.sleep(interval)
                renewed = await self.queue.renew_lease(job_id, worker_owner)
                if not renewed:
                    break
        except asyncio.CancelledError:
            return

    async def _worker_loop(self, worker: AutogradingWorker) -> None:
        self.log.info("Worker %s started", worker.id)
        worker_owner = self.queue.owner_for_worker(worker.id)

        try:
            while self.running:
                job: Optional[AutogradingJob] = None
                heartbeat_task: Optional[asyncio.Task] = None
                try:
                    job = await self.queue.claim_next_job(worker_owner)
                    if job is None:
                        await self.queue.wait_for_work()
                        continue

                    set_span_attributes(
                        {
                            "component": "autograde_service",
                            "autograde.worker.id": worker.id,
                            "autograde.job.id": job.id,
                        }
                    )

                    heartbeat_task = asyncio.create_task(
                        self._lease_heartbeat_loop(job.id, worker_owner)
                    )
                    await worker.process_job(job)

                    if heartbeat_task is not None:
                        heartbeat_task.cancel()
                        await asyncio.gather(heartbeat_task, return_exceptions=True)
                        heartbeat_task = None

                    await self._save_results(job, worker_owner)

                except asyncio.CancelledError:
                    self.log.info("Worker %s cancelled", worker.id)
                    break
                except Exception as e:
                    self.log.error("Worker %s encountered an error: %s", worker.id, e)
                    job_id = job.id if job else None
                    if job_id is not None:
                        try:
                            await self.queue.fail_job(job_id, str(e))
                        except Exception as fail_err:
                            self.log.error("Failed to record job failure for %s: %s", job_id, fail_err)
                    capture_exception(
                        e,
                        tags={
                            "component": "autograde_worker_loop",
                            "worker_id": worker.id,
                        },
                        extra={
                            "job_id": job_id,
                        },
                    )
                finally:
                    if heartbeat_task is not None:
                        heartbeat_task.cancel()
                        await asyncio.gather(heartbeat_task, return_exceptions=True)

        finally:
            self.log.info("Worker %s stopped", worker.id)

    async def _save_results(self, job: AutogradingJob, worker_owner: str = "") -> None:
        try:
            set_span_attributes(
                {
                    "component": "autograde_service",
                    "autograde.job.id": job.id,
                    "autograde.job.submission_id": job.submission_id,
                    "autograde.assignment.id": job.assignment.id,
                }
            )
            outbox_id = await self.queue.complete_job(
                job,
                worker_owner,
                stage_lti_outbox=bool(self.lti_client is not None),
            )
            self.log.info("Submission %s graded and persisted", job.submission_id)

            if outbox_id and self.lti_client is not None:
                await self.deliver_lti_outbox_entry(outbox_id)

        except Exception as e:
            self.log.error("Failed to save results for job %s: %s", job.id, e)
            capture_exception(
                e,
                tags={
                    "component": "autograde_service",
                    "stage": "save_results",
                },
                extra={
                    "job_id": getattr(job, "id", None),
                    "submission_id": getattr(job, "submission_id", None),
                },
            )
            raise

    def _load_outbox_entry_sync(self, outbox_id: str) -> Optional[dict]:
        with self.db_mgr.get_session() as session:
            entry = session.get(LTIGradeOutbox, outbox_id)
            if entry is None or entry.status == LTIPassbackStatus.DELIVERED:
                return None
            return {
                "id": entry.id,
                "submission_id": entry.submission_id,
                "lti_course_id": entry.lti_course_id,
                "lti_assignment_id": entry.lti_assignment_id,
                "lms_user_id": entry.lms_user_id,
                "score_given": entry.score_given,
                "score_maximum": entry.score_maximum,
                "attempts": entry.attempts,
            }

    def _mark_outbox_delivered_sync(self, outbox_id: str) -> None:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            entry = session.get(LTIGradeOutbox, outbox_id)
            if entry is not None:
                entry.status = LTIPassbackStatus.DELIVERED
                entry.delivered_at = now
                entry.last_error = None

    def _mark_outbox_failed_sync(self, outbox_id: str, error_msg: str) -> None:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            entry = session.get(LTIGradeOutbox, outbox_id)
            if entry is None:
                return
            entry.attempts = (entry.attempts or 0) + 1
            entry.last_error = error_msg
            if entry.attempts >= self.LTI_OUTBOX_MAX_ATTEMPTS:
                entry.status = LTIPassbackStatus.FAILED
            else:
                backoff = min(1800, 15 * (2 ** max(0, entry.attempts - 1)))
                entry.status = LTIPassbackStatus.PENDING
                entry.next_attempt_at = now + timedelta(seconds=backoff)

    async def deliver_lti_outbox_entry(self, outbox_id: str) -> bool:
        if self.lti_client is None:
            return False

        payload = await self.db_mgr.run_async(self._load_outbox_entry_sync, outbox_id)
        if payload is None:
            return True

        try:
            await self.lti_client.submit_score(
                payload["lti_course_id"],
                payload["lti_assignment_id"],
                payload["lms_user_id"],
                payload["score_given"],
                score_max=payload["score_maximum"],
            )

            await self.db_mgr.run_async(self._mark_outbox_delivered_sync, outbox_id)
            set_span_attributes(
                {
                    "component": "autograde_service",
                    "autograde.lti.assignment_id": payload["lti_assignment_id"],
                    "autograde.lti.user_id": payload["lms_user_id"],
                    "autograde.lti.score_sent": payload["score_given"],
                }
            )
            return True
        except Exception as lti_err:
            self.log.error(
                "LTI score passback failed for outbox %s (submission %s): %s",
                outbox_id,
                payload["submission_id"],
                lti_err,
            )
            await self.db_mgr.run_async(
                self._mark_outbox_failed_sync,
                outbox_id,
                str(lti_err),
            )
            capture_exception(
                lti_err,
                tags={
                    "component": "autograde_service",
                    "stage": "lti_submit_score",
                },
                extra={
                    "outbox_id": outbox_id,
                    "submission_id": payload["submission_id"],
                },
            )
            return False

    def _list_due_outbox_ids_sync(self, limit: int = 50) -> list[str]:
        now = utc_now()
        with self.db_mgr.get_session() as session:
            rows = (
                session.query(LTIGradeOutbox.id)
                .filter(
                    LTIGradeOutbox.status == LTIPassbackStatus.PENDING,
                    LTIGradeOutbox.next_attempt_at <= now,
                )
                .order_by(LTIGradeOutbox.next_attempt_at.asc())
                .limit(limit)
                .all()
            )
            return [r[0] for r in rows]

    async def retry_pending_lti_scores(self) -> int:
        if self.lti_client is None:
            return 0

        async with self.lock_mgr.hold("lti_grade_outbox_sweep", ttl_seconds=120) as acquired:
            if not acquired:
                return 0
            due_ids = await self.db_mgr.run_async(self._list_due_outbox_ids_sync)
            delivered = 0
            for oid in due_ids:
                if await self.deliver_lti_outbox_entry(oid):
                    delivered += 1
            return delivered

    async def submit_for_grading(
        self,
        assignment: Assignment,
        submission: Submission,
    ) -> str:
        if not self.enabled:
            exc = RuntimeError("Autograding service is not enabled")
            capture_exception(
                exc,
                tags={
                    "component": "autograde_service",
                    "stage": "submit_for_grading",
                },
                extra={
                    "assignment_id": assignment.id,
                    "submission_id": submission.id,
                },
            )
            raise exc

        self.log.debug("Enqueuing assignment %s submission %s", assignment.id, submission.id)
        set_span_attributes(
            {
                "component": "autograde_service",
                "autograde.assignment.id": assignment.id,
                "autograde.submission.id": submission.id,
            }
        )
        return await self.queue.enqueue_submission(submission.id, assignment.id)
