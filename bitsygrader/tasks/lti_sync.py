from __future__ import annotations

import asyncio
import logging
from typing import Optional

from ..config.config import BitsyGraderConfig
from ..core.database.connection import DatabaseManager
from ..core.database.locks import DistributedLockManager
from ..core.exceptions.config import ConfigurationError
from ..core.models import Course, Enrollment, User
from ..core.models.enum import UserRole
from ..core.observability import capture_exception, set_span_attributes
from ..core.utils.lti import LTIClient, LTIConfig, LTIError, Member
from ..repositories import EnrollmentRepository, UserRepository
from ..repositories.course import CourseRepository


class LTISyncTask:

    LOCK_NAME = "lti_roster_sync"
    LOCK_TTL_SECONDS = 300

    def __init__(
        self,
        config: BitsyGraderConfig,
        db_mgr: DatabaseManager,
        client: Optional[LTIClient] = None,
    ):
        self.config = config
        self.db_mgr = db_mgr
        self.lock_mgr = DistributedLockManager(db_mgr)
        self.log = logging.getLogger("LTISyncTask")

        self.enrollment_repo = EnrollmentRepository(self.db_mgr)
        self.user_repo = UserRepository(self.db_mgr)
        self.course_repo = CourseRepository(self.db_mgr)

        self.client = client
        if self.client is None and self.config.lti.enabled and self.config.lti.sync_task.enabled:
            try:
                self.client = self._create_client()
            except Exception as e:
                self.log.error("Failed to create LTI client: %s", e)
                capture_exception(
                    e,
                    tags={
                        "component": "lti_sync_task",
                        "stage": "init_client",
                    },
                )
                raise ConfigurationError(f"Failed to create LTI client: {e}") from e

    def _capture_error(self, exc: Exception, stage: str, extra: Optional[dict] = None):
        capture_exception(
            exc,
            tags={
                "component": "lti_sync_task",
                "stage": stage,
            },
            extra=extra or {},
        )

    def _create_client(self) -> LTIClient:
        priv_key = None
        key_path = self.config.lti.key_path
        if key_path:
            try:
                with open(key_path, "r", encoding="utf-8") as f:
                    priv_key = f.read()
            except Exception as e:
                self.log.error("Failed to read LTI private key from %s: %s", key_path, e)
                self._capture_error(
                    e,
                    stage="load_private_key",
                    extra={"key_path": key_path},
                )
                raise ConfigurationError(
                    f"Failed to read LTI private key from {key_path}: {e}"
                ) from e

        lti_cfg = LTIConfig(
            client_id=self.config.lti.client_id,
            platform_url=self.config.lti.lms_url,
            token_url=self.config.lti.token_url,
            private_key=priv_key,
            platform=self.config.lti.platform,
            lms_lti_url=self.config.lti.lti_url,
            nrps_url=self.config.lti.nrps_url,
            timeout=30,
        )

        lti_cfg.validate()
        return LTIClient(lti_cfg)

    async def sync(self):
        if not self.config.lti.enabled or not self.config.lti.sync_task.enabled:
            self.log.info("LTI sync task is disabled. Skipping sync.")
            return

        if not self.client:
            self.log.error("LTI client is not initialized. Cannot perform sync.")
            return

        async with self.lock_mgr.hold(self.LOCK_NAME, ttl_seconds=self.LOCK_TTL_SECONDS) as acquired:
            if not acquired:
                self.log.debug("Another replica is currently running LTI sync; skipping.")
                return

            set_span_attributes(
                {
                    "component": "lti_sync_task",
                    "lti.sync.enabled": True,
                }
            )
            try:
                courses = await self.db_mgr.run_async(self.course_repo.get_all, 0, 10000)
                active_lti_courses = [c for c in courses if c.active and c.lti_id]

                set_span_attributes(
                    {
                        "lti.sync.active_course_count": len(active_lti_courses),
                    }
                )
                for c in active_lti_courses:
                    try:
                        await self.sync_course(c.lti_id)
                    except Exception as e:
                        self.log.error(
                            "Failed to sync course %s (LTI ID: %s): %s",
                            c.label,
                            c.lti_id,
                            e,
                        )
                        self._capture_error(
                            e,
                            stage="sync_course",
                            extra={
                                "course_label": c.label,
                                "lti_course_id": c.lti_id,
                            },
                        )
                        continue

                self.log.info("Successfully synced LTI courses.")

            except Exception as e:
                self.log.error("Failed to sync LTI courses: %s", e)
                self._capture_error(e, stage="sync")

    async def sync_course(self, course_id: str):
        if not self.client or not course_id:
            return

        set_span_attributes(
            {
                "component": "lti_sync_task",
                "lti.course_id": course_id,
            }
        )
        try:
            members = await self.client.get_memberships(course_id)

            if not members:
                self.log.warning("No members found for course %s.", course_id)
                await self._deactivate_all_enrollments_for_course(course_id)
                return

            set_span_attributes(
                {
                    "lti.members.count": len(members),
                }
            )
            user_ids = set()

            for m in members:
                if not m.user_id:
                    continue
                try:
                    user_ids.add(m.user_id)
                    await self.db_mgr.run_async(self._process_member_sync, course_id, m)
                except Exception as e:
                    self.log.error(
                        "Failed to process member %s for course %s: %s",
                        m.user_id,
                        course_id,
                        e,
                    )
                    continue

            await self._deactivate_missing_enrollments(course_id, user_ids)
            self.log.info("Successfully synced course %s.", course_id)

        except LTIError as e:
            self.log.error("LTI error while syncing course %s: %s", course_id, e)
            self._capture_error(
                e,
                stage="sync_course_lti",
                extra={"course_id": course_id},
            )
        except Exception as e:
            self.log.error("Unexpected error while syncing course %s: %s", course_id, e)
            self._capture_error(
                e,
                stage="sync_course_unexpected",
                extra={"course_id": course_id},
            )

    def _process_member_sync(self, lti_course_id: str, member: Member) -> None:
        role = UserRole.INSTRUCTOR if member.is_instructor else UserRole.STUDENT

        with self.db_mgr.get_session() as session:
            student = session.query(User).filter_by(lms_user_id=member.user_id).first()
            if student is None:
                student = session.get(User, member.user_id)
            if student is None and member.username:
                student = session.query(User).filter_by(hub_username=member.username).first()

            if student is None:
                student = User(
                    id=member.user_id,
                    lms_user_id=member.user_id,
                    first_name=member.given_name or "",
                    last_name=member.family_name or "",
                    email=member.email or "",
                    active=True,
                )
                session.add(student)
                session.flush()
                self.log.info(
                    "Created user %s - %s %s",
                    student.id,
                    member.given_name,
                    member.family_name,
                )
            else:
                if student.first_name != (member.given_name or ""):
                    student.first_name = member.given_name or ""
                if student.last_name != (member.family_name or ""):
                    student.last_name = member.family_name or ""
                if member.email and student.email != member.email:
                    student.email = member.email
                if not student.lms_user_id:
                    student.lms_user_id = member.user_id

            course = session.query(Course).filter_by(lti_id=lti_course_id).first()
            if course is None:
                course_label = f"lti_course_{lti_course_id}"
                course = Course(
                    label=course_label,
                    title=f"Course {lti_course_id}",
                    lti_id=lti_course_id,
                    active=True,
                )
                session.add(course)
                session.flush()
                self.log.info("Created course %s with LTI ID %s", course_label, lti_course_id)

            enrollment = (
                session.query(Enrollment)
                .filter_by(user_id=student.id, course_id=course.label)
                .first()
            )
            if enrollment is not None:
                if enrollment.role != role:
                    enrollment.role = role
                if not enrollment.active:
                    enrollment.active = True
            else:
                session.add(
                    Enrollment(
                        user_id=student.id,
                        course_id=course.label,
                        role=role,
                        active=True,
                    )
                )

    def _deactivate_missing_enrollments_sync(
        self,
        lti_course_id: str,
        current_lms_user_ids: set[str],
    ) -> int:
        with self.db_mgr.get_session() as session:
            course = session.query(Course).filter_by(lti_id=lti_course_id).first()
            if course is None:
                return 0

            active_enrollments = (
                session.query(Enrollment)
                .filter_by(course_id=course.label, active=True)
                .all()
            )
            deactivated = 0
            for enrollment in active_enrollments:
                student = session.get(User, enrollment.user_id)
                if student is None:
                    continue
                student_in_lms = (
                    student.id in current_lms_user_ids
                    or (student.lms_user_id and student.lms_user_id in current_lms_user_ids)
                )
                if not student_in_lms:
                    enrollment.active = False
                    deactivated += 1
            return deactivated

    async def _deactivate_missing_enrollments(
        self,
        lti_course_id: str,
        current_lms_user_ids: set[str],
    ) -> None:
        try:
            count = await self.db_mgr.run_async(
                self._deactivate_missing_enrollments_sync,
                lti_course_id,
                current_lms_user_ids,
            )
            if count > 0:
                self.log.info(
                    "Deactivated %s enrollments for LTI course %s",
                    count,
                    lti_course_id,
                )
        except Exception as e:
            self.log.error(
                "Error deactivating missing enrollments for course %s: %s",
                lti_course_id,
                e,
            )
            self._capture_error(
                e,
                stage="deactivate_missing_enrollments",
                extra={"course_id": lti_course_id},
            )

    def _deactivate_all_enrollments_sync(self, lti_course_id: str) -> int:
        with self.db_mgr.get_session() as session:
            course = session.query(Course).filter_by(lti_id=lti_course_id).first()
            if course is None:
                return 0
            active_enrollments = (
                session.query(Enrollment)
                .filter_by(course_id=course.label, active=True)
                .all()
            )
            for enrollment in active_enrollments:
                enrollment.active = False
            return len(active_enrollments)

    async def _deactivate_all_enrollments_for_course(self, lti_course_id: str) -> None:
        try:
            count = await self.db_mgr.run_async(
                self._deactivate_all_enrollments_sync,
                lti_course_id,
            )
            if count > 0:
                self.log.warning(
                    "Deactivated all %s enrollments for LTI course %s - no members found in LMS",
                    count,
                    lti_course_id,
                )
        except Exception as e:
            self.log.error(
                "Error deactivating all enrollments for course %s: %s",
                lti_course_id,
                e,
            )
            self._capture_error(
                e,
                stage="deactivate_all_enrollments",
                extra={"course_id": lti_course_id},
            )
