from __future__ import annotations

import functools

from sqlalchemy.orm import selectinload
from tornado.web import HTTPError

from ..database.connection import DatabaseManager
from ..models import Assignment, Course, Enrollment, Notebook, User
from .permissions import PermissionManager
from .policies import POLICY_STORE

permission_manager = PermissionManager(POLICY_STORE)


def _check_permission(
    db_mgr: DatabaseManager,
    user: User,
    action: str,
    course_id: str | None,
    assignment_id: str | None,
) -> tuple[dict, tuple[int, str] | None]:
    with db_mgr.get_session() as session:
        context: dict = {}

        if course_id:
            course = session.query(Course).filter_by(label=course_id).first()
            if not course:
                return {}, (404, "Course not found.")
            context["course"] = course

        if assignment_id:
            assignment = (
                session.query(Assignment)
                .options(
                    selectinload(Assignment.course),
                    selectinload(Assignment.assets),
                    selectinload(Assignment.notebooks).selectinload(Notebook.cells),
                )
                .filter_by(id=assignment_id)
                .first()
            )
            if not assignment:
                return {}, (404, "Assignment not found.")
            context["assignment"] = assignment
            context.setdefault("course", assignment.course)

        if "course" in context:
            context["enrollment"] = (
                session.query(Enrollment)
                .filter_by(user_id=user.id, course_id=context["course"].label, active=True)
                .first()
            )

        if not permission_manager.check(user, action, {**context, "db_session": session}):
            return {}, (403, "You do not have permission to perform this action.")

        return context, None


async def authorize(
    db_mgr: DatabaseManager,
    user: User,
    action: str,
    course_id: str | None = None,
    assignment_id: str | None = None,
) -> dict:
    context, denied = await db_mgr.run_async(
        _check_permission, db_mgr, user, action, course_id, assignment_id
    )
    if denied:
        status_code, reason = denied
        raise HTTPError(status_code, reason=reason, log_message=reason)
    return context


def require_permission(action: str):

    def decorator(handler_method):
        @functools.wraps(handler_method)
        async def wrapper(self, *args, **kwargs):
            raw_user, current_user = await self.resolve_current_user()
            if not raw_user or not current_user:
                raise HTTPError(401, reason="Authentication required.")

            kwargs["auth_ctx"] = await authorize(
                self.db_mgr,
                current_user,
                action,
                course_id=kwargs.get("course_id"),
                assignment_id=kwargs.get("assignment_id"),
            )
            return await handler_method(self, *args, **kwargs)

        return wrapper

    return decorator
