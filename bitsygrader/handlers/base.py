from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, Optional
from uuid import uuid4

from jupyterhub.services.auth import HubAuthenticated
from jupyterhub.utils import url_path_join
from sqlalchemy.orm import joinedload
from tornado import httputil
from tornado.log import app_log
from tornado.web import HTTPError, RequestHandler

from ..core.models import User
from ..core.observability import capture_exception, set_span_attributes, set_user_context
from ..core.utils.hub import HubApiClient
from ..repositories.asset import AssignmentAssetRepository
from ..repositories.assignment import AssignmentRepository
from ..repositories.course import CourseRepository
from ..repositories.submission import SubmissionRepository
from ..repositories.user import EnrollmentRepository, UserRepository
from ..services.assignment import AssignmentService
from ..services.course import CourseService
from ..services.submission import SubmissionService

if TYPE_CHECKING:
    from bitsygrader.hub import BitsyGraderApplication


def _extract_lms_user_id_from_auth_state(auth_state: dict, fallback_name: str) -> str:
    for key in ("lti13_user", "lti_user", "oauth_user", "user_info"):
        nested = auth_state.get(key)
        if isinstance(nested, dict):
            sub = nested.get("sub") or nested.get("user_id")
            if sub and isinstance(sub, str):
                return sub
    direct_sub = auth_state.get("sub") or auth_state.get("lms_user_id")
    if direct_sub and isinstance(direct_sub, str):
        return direct_sub
    return fallback_name


class BaseHandler(HubAuthenticated, RequestHandler):
    application: "BitsyGraderApplication"

    def __init__(
        self,
        application: "BitsyGraderApplication",
        request: httputil.HTTPServerRequest,
        **kwargs: Any,
    ):
        super().__init__(application, request, **kwargs)
        self.db_mgr = self.application.db_mgr
        self.storage = getattr(self.application, "storage", None)
        self.config = getattr(self.application, "config", None) or self.settings.get("config")
        self.log = logging.getLogger(__name__)
        self.lti_client = self.application.lti_client
        self.hub_client = getattr(self.application, "hub_client", None) or HubApiClient()
        self._resolved_user_pair: Optional[tuple[Any, Any]] = None

    def _initialize(self):
        super()._initialize()
        self.request_id = self.request.headers.get("X-Request-ID") or uuid4().hex
        self.set_header("X-Request-ID", self.request_id)
        try:
            import sentry_sdk

            sentry_sdk.set_tag("request_id", self.request_id)
            sentry_sdk.set_context(
                "http",
                {
                    "method": self.request.method,
                    "path": self.request.path,
                    "query": self.request.query,
                },
            )
        except Exception:
            pass

        set_span_attributes(
            {
                "http.request_id": self.request_id,
                "http.method": self.request.method,
                "http.target": self.request.path,
                "http.query": self.request.query or "",
            }
        )

    async def prepare(self):
        maybe_coro = super().prepare()
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

        if not hasattr(self, "_hub_auth_user_cache"):
            await asyncio.to_thread(self.get_current_user)

    def on_finish(self) -> None:
        super().on_finish()
        self.db_mgr.remove_session()

    def _lookup_user_sync(self, hub_username: str, lms_id: Optional[str] = None) -> Optional[User]:
        with self.db_mgr.get_session() as session:
            user = (
                session.query(User)
                .options(joinedload(User.enrollments))
                .filter(User.id == hub_username)
                .first()
            )
            if user is None:
                user = (
                    session.query(User)
                    .options(joinedload(User.enrollments))
                    .filter(User.lms_user_id == (lms_id or hub_username))
                    .first()
                )
            if user is not None:
                _ = list(user.enrollments)
                session.expunge_all()
            return user

    def _provision_or_link_user_sync(self, hub_username: str, auth_state: dict) -> Optional[User]:
        lms_sub = _extract_lms_user_id_from_auth_state(auth_state, hub_username)
        with self.db_mgr.get_session() as session:
            existing = (
                session.query(User)
                .options(joinedload(User.enrollments))
                .filter(User.lms_user_id == lms_sub)
                .first()
            )
            if existing is None:
                existing = (
                    session.query(User)
                    .options(joinedload(User.enrollments))
                    .filter(User.id == hub_username)
                    .first()
                )

            if existing is None:
                existing = User(
                    id=hub_username,
                    lms_user_id=lms_sub,
                    first_name=(
                        auth_state.get("first_name")
                        or auth_state.get("given_name")
                        or ""
                    ),
                    last_name=(
                        auth_state.get("last_name")
                        or auth_state.get("family_name")
                        or ""
                    ),
                    email=auth_state.get("email") or "",
                    active=True,
                )
                session.add(existing)
                session.flush()
                session.refresh(existing)

            _ = list(existing.enrollments)
            session.expunge_all()
            return existing

    def _attach_user_observability(self, raw_user: dict, user: User) -> None:
        setattr(user, "is_admin", raw_user.get("admin", False))
        try:
            from sentry_sdk import set_user

            set_user(
                {
                    "id": user.id,
                    "username": getattr(user, "lms_user_id", None),
                    "is_admin": getattr(user, "is_admin", False),
                }
            )
        except Exception:
            pass

        set_user_context(
            user_id=user.id,
            username=getattr(user, "lms_user_id", None),
            is_admin=getattr(user, "is_admin", False),
        )

    async def resolve_current_user(self):
        if self._resolved_user_pair is not None:
            return self._resolved_user_pair

        if hasattr(self, "_hub_auth_user_cache"):
            raw_user = self._hub_auth_user_cache
        else:
            raw_user = await asyncio.to_thread(self.get_current_user)

        if not raw_user:
            self.log.warning("No current user")
            return None, None

        hub_username = raw_user.get("name") if isinstance(raw_user, dict) else None
        if not hub_username:
            self.log.warning("Authenticated user payload missing 'name'")
            return None, None

        user = await self.db_mgr.run_async(self._lookup_user_sync, hub_username)

        if not user:
            try:
                hub_user = await self.hub_client.query_jupyterhub_api(
                    "GET",
                    url_path_join("users", hub_username),
                )
            except Exception as exc:
                self.log.error(
                    "Failed to retrieve JupyterHub user %s: %s", hub_username, exc
                )
                capture_exception(
                    exc,
                    tags={"component": "handler_base", "stage": "fetch_hub_user"},
                    extra={"lms_user_id": hub_username},
                )
                return None, None

            auth_state = hub_user.get("auth_state") if isinstance(hub_user, dict) else {}
            if not isinstance(auth_state, dict):
                auth_state = {}

            try:
                user = await self.db_mgr.run_async(
                    self._provision_or_link_user_sync,
                    hub_username,
                    auth_state,
                )
            except Exception as exc:
                self.log.error("Failed to auto-provision user %s: %s", hub_username, exc)
                capture_exception(
                    exc,
                    tags={
                        "component": "handler_base",
                        "stage": "auto_provision_user",
                    },
                    extra={"lms_user_id": hub_username},
                )
                return None, None

            if not user:
                return None, None
            self.log.info("Provisioned user record for %s", hub_username)

        self._attach_user_observability(raw_user, user)
        self._resolved_user_pair = (raw_user, user)
        return raw_user, user

    @property
    def course_repo(self) -> CourseRepository:
        return CourseRepository(self.db_mgr)

    @property
    def course_service(self) -> CourseService:
        return CourseService(
            self.course_repo,
            self.enrollment_repo,
            db_mgr=self.db_mgr,
            storage=self.storage,
        )

    @property
    def assignment_repo(self) -> AssignmentRepository:
        return AssignmentRepository(self.db_mgr)

    @property
    def assignment_service(self) -> AssignmentService:
        return AssignmentService(
            self.assignment_repo,
            self.submission_repo,
            self.asset_repo,
            self.db_mgr,
            self.lti_client,
            storage=self.storage,
        )

    @property
    def asset_repo(self):
        return AssignmentAssetRepository(self.db_mgr)

    @property
    def user_repo(self) -> UserRepository:
        return UserRepository(self.db_mgr)

    @property
    def enrollment_repo(self) -> EnrollmentRepository:
        return EnrollmentRepository(self.db_mgr)

    @property
    def submission_repo(self) -> SubmissionRepository:
        return SubmissionRepository(self.db_mgr)

    @property
    def submission_service(self) -> SubmissionService:
        return SubmissionService(self.submission_repo, self.application.autograde_service)

    @property
    def db_session(self):
        return self.db_mgr.Session()

    def initialize(self, *args, **kwargs):
        super().initialize(*args, **kwargs)
        self.request_id = self.request.headers.get("X-Request-ID") or uuid4().hex
        self.set_header("X-Request-ID", self.request_id)

    def write_error(self, status_code: int, **kwargs):
        self.set_header("Content-Type", "application/json")
        reason = self._reason
        if "exc_info" in kwargs:
            exc_type, exc, tb = kwargs["exc_info"]
            app_log.error(
                f"[{self.request_id}] Unhandled exception: {exc}",
                exc_info=kwargs["exc_info"],
            )
            if isinstance(exc, HTTPError) and exc.log_message:
                reason = exc.log_message
            else:
                reason = "Internal server error"
            should_capture = True
            if isinstance(exc, HTTPError) and getattr(exc, "status_code", status_code) < 500:
                should_capture = False
            if should_capture:
                capture_exception(
                    exc,
                    tags={
                        "handler": self.__class__.__name__,
                    },
                    extra={
                        "request_id": self.request_id,
                        "method": self.request.method,
                        "path": self.request.path,
                        "query": self.request.query,
                        "status_code": status_code,
                    },
                )
        set_span_attributes(
            {
                "http.status_code": status_code,
                "http.response.error_message": reason,
                "http.response.request_id": self.request_id,
            }
        )
        body = {
            "error": {
                "code": status_code,
                "message": reason,
                "request_id": self.request_id,
            }
        }
        self.finish(json.dumps(body))
