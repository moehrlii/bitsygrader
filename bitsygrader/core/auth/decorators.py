from __future__ import annotations

import functools

from sqlalchemy.orm import selectinload
from tornado.web import HTTPError

from ..models import Assignment, Course, Enrollment, Notebook
from .permissions import PermissionManager
from .policies import POLICY_STORE

permission_manager = PermissionManager(POLICY_STORE)


def _evaluate_permission_sync(
    db_mgr,
    current_user,
    action: str,
    course_id: str | None,
    assignment_id: str | None,
) -> tuple[bool, int | None, str | None, dict]:
    with db_mgr.get_session() as session:
        context: dict = {"db_session": session}

        if course_id:
            course = session.query(Course).filter_by(label=course_id).first()
            if not course:
                return False, 404, "Course not found.", {}
            context["course"] = course
            context["enrollment"] = (
                session.query(Enrollment)
                .filter_by(user_id=current_user.id, course_id=course_id, active=True)
                .first()
            )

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
                return False, 404, "Assignment not found.", {}
            context["assignment"] = assignment
            if "course" not in context:
                context["course"] = assignment.course
                context["enrollment"] = (
                    session.query(Enrollment)
                    .filter_by(
                        user_id=current_user.id,
                        course_id=assignment.course.label,
                        active=True,
                    )
                    .first()
                )

            _ = assignment.course
            _ = list(assignment.assets)
            for nb in assignment.notebooks:
                _ = list(nb.cells)

        is_allowed = permission_manager.check(current_user, action, context)
        if not is_allowed:
            return False, 403, "You do not have permission to perform this action.", {}

        detached_ctx = {k: v for k, v in context.items() if k != "db_session"}
        session.expunge_all()
        return True, None, None, detached_ctx


def require_permission(action: str):

    def decorator(handler_method):
        @functools.wraps(handler_method)
        async def wrapper(self, *args, **kwargs):
            raw_user, current_user = await self.resolve_current_user()

            if not raw_user or not current_user:
                raise HTTPError(401, reason="Authentication required.")

            course_id = kwargs.get("course_id")
            assignment_id = kwargs.get("assignment_id")

            is_allowed, err_code, err_reason, detached_ctx = await self.db_mgr.run_async(
                _evaluate_permission_sync,
                self.db_mgr,
                current_user,
                action,
                course_id,
                assignment_id,
            )
            if not is_allowed:
                raise HTTPError(err_code or 403, reason=err_reason, log_message=err_reason)

            kwargs["auth_ctx"] = detached_ctx
            return await handler_method(self, *args, **kwargs)

        return wrapper

    return decorator
