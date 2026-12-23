from typing import Optional
from sqlalchemy.exc import SQLAlchemyError
from ..core.exceptions import DatabaseError
from ..core.models import User, Enrollment
from sqlalchemy.orm import Session, joinedload
from .base import BaseRepository
from ..core.database.connection import DatabaseManager
from ..core.models.enum import UserRole


class UserRepository(BaseRepository[User]):
    def __init__(self, db_mgr: DatabaseManager):
        super().__init__(User, db_mgr)

    def get_by_lms_user_id(self, lms_user_id: str) -> Optional[User]:
        with self.db_manager.get_session() as session:
            try:
                user = (
                    session.query(self.model)
                    .options(joinedload(self.model.enrollments))
                    .filter_by(lms_user_id=lms_user_id)
                    .first()
                )
                return user
            except SQLAlchemyError as e:
                raise DatabaseError(f"Failed to retrieve User with lms_user_id {lms_user_id}: {str(e)}") from e

    def get_by_hub_username(self, hub_username: str) -> Optional[User]:
        """Find the user behind a JupyterHub account, including records not linked to it yet."""
        with self.db_manager.get_session() as session:
            user = (
                self._find(session, hub_username=hub_username)
                or self._find(session, id=hub_username)
                or self._find(session, lms_user_id=hub_username)
            )
            if user and not user.hub_username and user.id == hub_username:
                user.hub_username = hub_username
            return user

    def link_or_create(
        self,
        hub_username: str,
        lms_user_id: str,
        first_name: str,
        last_name: str,
        email: str,
    ) -> User:
        """Link a JupyterHub account to its user record, creating the record if there is none."""
        with self.db_manager.get_session() as session:
            user = (
                self._find(session, hub_username=hub_username)
                or self._find(session, lms_user_id=lms_user_id)  # Synced from the LMS before first login
                or self._find(session, id=hub_username)
            )
            if user is None:
                user = User(id=hub_username, active=True, enrollments=[])
                session.add(user)

            # Only fill the gaps, the LMS sync keeps the profile up to date.
            user.hub_username = user.hub_username or hub_username
            user.lms_user_id = user.lms_user_id or lms_user_id
            user.first_name = user.first_name or first_name
            user.last_name = user.last_name or last_name
            user.email = user.email or email
            return user

    @staticmethod
    def _find(session: Session, **criteria) -> Optional[User]:
        return session.query(User).options(joinedload(User.enrollments)).filter_by(**criteria).first()


class EnrollmentRepository(BaseRepository[Enrollment]):
    def __init__(self, db_mgr: DatabaseManager):
        super().__init__(Enrollment, db_mgr)

    def get_by_user_and_course(self, user_id: str, course_id: str) -> Optional[Enrollment]:
        with self.db_manager.get_session() as session:
            try:
                enrollment = session.query(self.model).filter_by(
                    user_id=user_id,
                    course_id=course_id,
                    active=True
                ).first()
                return enrollment
            except SQLAlchemyError as e:
                raise DatabaseError(
                    f"Failed to retrieve Enrollment for user {user_id} in course {course_id}: {str(e)}") from e

    def get_by_course(self, course_id: str) -> list[Enrollment]:
        with self.db_manager.get_session() as session:
            try:
                enrollments = session.query(self.model).filter_by(
                    course_id=course_id,
                    active=True
                ).all()
                return enrollments
            except SQLAlchemyError as e:
                raise DatabaseError(f"Failed to retrieve Enrollments for course {course_id}: {str(e)}") from e

    def list_instructors_by_course(self, course_id: str) -> list[User]:
        with self.db_manager.get_session() as session:
            try:
                instructors = (
                    session.query(User)
                    .join(Enrollment)
                    .filter(Enrollment.course_id == course_id, Enrollment.role == UserRole.INSTRUCTOR,
                            Enrollment.active == True)
                    .all()
                )
                return instructors
            except SQLAlchemyError as e:
                raise DatabaseError(f"Failed to retrieve Instructors for course {course_id}: {str(e)}") from e

    def list_students_by_course(self, course_id: str) -> list[User]:
        with self.db_manager.get_session() as session:
            try:
                students = (
                    session.query(User)
                    .join(Enrollment)
                    .filter(Enrollment.course_id == course_id, Enrollment.role == UserRole.STUDENT, Enrollment.active == True)
                    .all()
                )
                return students
            except SQLAlchemyError as e:
                raise DatabaseError(f"Failed to retrieve Students for course {course_id}: {str(e)}") from e

    def get_student_count_by_course(self, course_id: str) -> int:
        with self.db_manager.get_session() as session:
            try:
                count = (
                    session.query(User)
                    .join(Enrollment)
                    .filter(Enrollment.course_id == course_id, Enrollment.role == UserRole.STUDENT, Enrollment.active == True)
                    .count()
                )
                return count
            except SQLAlchemyError as e:
                raise DatabaseError(f"Failed to count Students for course {course_id}: {str(e)}") from e
