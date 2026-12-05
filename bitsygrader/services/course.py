from __future__ import annotations

import logging
from typing import List, Optional

from ..core.auth.decorators import permission_manager
from ..core.database.connection import DatabaseManager
from ..core.exceptions.database import DatabaseError
from ..core.models import Assignment, AssignmentAsset
from ..core.models.course import Course as CourseModel
from ..core.models.enum import UserRole
from ..core.storage import StorageBackend
from ..repositories import EnrollmentRepository
from ..repositories.course import CourseRepository
from ..schemas.course import CreateCourseRequest, UpdateCourseRequest


class CourseService:
    def __init__(
        self,
        repo: CourseRepository,
        enrollment_repo: EnrollmentRepository,
        db_mgr: Optional[DatabaseManager] = None,
        storage: Optional[StorageBackend] = None,
    ):
        self.repo = repo
        self.enrollment_repo = enrollment_repo
        self.db_mgr = db_mgr or repo.db_manager
        self.storage = storage
        self.log = logging.getLogger(__name__)

    def _list_courses_with_permissions_sync(self, user) -> tuple[List[CourseModel], dict]:
        all_courses = self.repo.list_all(skip=0, limit=1000)
        visible_courses: List[CourseModel] = []
        for course in all_courses:
            enrollment = next(
                (
                    e
                    for e in user.enrollments
                    if e.course_id == course.label and getattr(e, "active", True)
                ),
                None,
            )
            context = {
                "course": course,
                "enrollment": enrollment,
            }
            if permission_manager.check(user, "course:view", context):
                try:
                    progress = self.repo.get_progress_by_user_and_course(
                        user_id=user.id,
                        course_id=course.label,
                    )
                    setattr(course, "progress", progress)
                except Exception:
                    setattr(course, "progress", None)

                try:
                    instructors = self.enrollment_repo.list_instructors_by_course(course.label)
                    instructor_names = [instructor.full_name for instructor in instructors]
                    setattr(course, "instructors", instructor_names)
                except Exception:
                    setattr(course, "instructors", None)

                is_instructor = enrollment and enrollment.role == UserRole.INSTRUCTOR
                if is_instructor or getattr(user, "is_admin", False):
                    try:
                        student_count = self.enrollment_repo.get_student_count_by_course(
                            course.label
                        )
                        setattr(course, "student_count", student_count)
                    except Exception:
                        setattr(course, "student_count", None)
                else:
                    setattr(course, "student_count", None)

                visible_courses.append(course)

        with self.db_mgr.get_session() as session:
            permissions = permission_manager.get_all_permissions(
                user,
                session,
                resources={"course": visible_courses},
            )
        return visible_courses, permissions

    async def list_courses_with_permissions(self, user) -> tuple[List[CourseModel], dict]:
        return await self.db_mgr.run_async(self._list_courses_with_permissions_sync, user)

    def _create_course_sync(self, request_model: CreateCourseRequest) -> CourseModel:
        existing = self.repo.get(request_model.label)
        if existing:
            raise DatabaseError(f"Course with label '{request_model.label}' already exists.")
        data = request_model.model_dump()
        return self.repo.create(**data)

    async def create_course(self, request_model: CreateCourseRequest) -> CourseModel:
        return await self.db_mgr.run_async(self._create_course_sync, request_model)

    def _update_course_sync(self, course_id: str, request_model: UpdateCourseRequest) -> CourseModel:
        existing = self.repo.get(course_id)
        if not existing:
            raise DatabaseError(f"Course with label '{course_id}' not found.")
        data = request_model.model_dump(exclude_unset=True)
        try:
            updated = self.repo.update(course_id, **data)
            if updated is None:
                raise DatabaseError(f"Course with label '{course_id}' not found.")
            return updated
        except DatabaseError:
            raise
        except Exception as e:
            raise DatabaseError(f"Course update failed: {e}") from e

    async def update_course(self, course_id: str, request_model: UpdateCourseRequest) -> CourseModel:
        return await self.db_mgr.run_async(self._update_course_sync, course_id, request_model)

    def _delete_course_and_collect_assets_sync(self, course_id: str) -> list[str]:
        with self.db_mgr.get_session() as session:
            existing = session.get(CourseModel, course_id)
            if not existing:
                raise DatabaseError(f"Course with label '{course_id}' not found.")
            asset_rows = (
                session.query(AssignmentAsset.id)
                .join(Assignment, AssignmentAsset.assignment_id == Assignment.id)
                .filter(Assignment.course_id == course_id)
                .all()
            )
            asset_keys = [row[0] for row in asset_rows]
            session.delete(existing)
            return asset_keys

    async def delete_course(self, course_id: str) -> None:
        asset_keys = await self.db_mgr.run_async(
            self._delete_course_and_collect_assets_sync,
            course_id,
        )
        if asset_keys and self.storage is not None:
            try:
                await self.storage.delete_many(asset_keys)
            except Exception as e:
                self.log.warning(
                    "Deleted course %s but failed to remove %s stored assets: %s",
                    course_id,
                    len(asset_keys),
                    e,
                )
