from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import TYPE_CHECKING, Any, Optional
from uuid import uuid4

from jupyterhub.services.auth import HubAuthenticated, UserNotAllowed
from jupyterhub.utils import url_path_join
from tornado import httputil
from tornado.log import app_log
from tornado.web import HTTPError, RequestHandler

from ..core.models import User
from ..core.observability import capture_exception, set_span_attributes, set_user_context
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


def _get_nested_claim(payload: dict, dotted_path: str) -> Optional[str]:
    current: Any = payload
    for part in dotted_path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    if isinstance(current, (str, int)) and str(current).strip():
        return str(current).strip()
    return None


def _extract_lms_user_id_from_auth_state(
    auth_state: dict,
    fallback_name: str,
    *,
    claim_path: Optional[str] = None,
) -> str:
    if claim_path:
        configured_val = _get_nested_claim(auth_state, claim_path.strip())
        if configured_val:
            return configured_val

    for key in ("lti13_user", "lti_user", "oauth_user", "user_info"):
        nested = auth_state.get(key)
        if isinstance(nested, dict):
            sub = nested.get("sub") or nested.get("user_id")
            if sub is not None and str(sub).strip():
                return str(sub).strip()

    direct_sub = auth_state.get("sub") or auth_state.get("lms_user_id")
    if direct_sub is not None and str(direct_sub).strip():
        return str(direct_sub).strip()

    return fallback_name


def _extract_profile_from_auth_state(auth_state: dict) -> tuple[str, str, str]:
    candidates: list[dict] = [auth_state]
    for key in ("lti13_user", "lti_user", "oauth_user", "user_info"):
        nested = auth_state.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)

    first_name = ""
    last_name = ""
    email = ""

    for src in candidates:
        if not first_name:
            first_name = str(src.get("first_name") or src.get("given_name") or "").strip()
        if not last_name:
            last_name = str(src.get("last_name") or src.get("family_name") or "").strip()
        if not email:
            email = str(src.get("email") or "").strip()

    return first_name, last_name, email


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
        self.storage = self.application.storage
        self.config = self.application.config
        self.log = logging.getLogger(__name__)
        self.lti_client = self.application.lti_client
        self.hub_client = self.application.hub_client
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

    def check_hub_user(self, user_model: dict):
        try:
            return super().check_hub_user(user_model)
        except UserNotAllowed:
            service_name = os.getenv("JUPYTERHUB_SERVICE_NAME", "bitsygrader")
            required_scope = f"access:services!service={service_name}"
            username = user_model.get("name", "unknown")
            scopes = user_model.get("scopes", [])
            msg = (
                f"JupyterHub token for user '{username}' lacks required scope '{required_scope}'."
            )
            self.log.warning("%s (token scopes: %s)", msg, scopes)
            raise HTTPError(status_code=403, reason="Forbidden", log_message=msg)

    async def prepare(self):
        maybe_coro = super().prepare()
        if asyncio.iscoroutine(maybe_coro):
            await maybe_coro

        if not hasattr(self, "_hub_auth_user_cache"):
            await asyncio.to_thread(self.get_current_user)

    def on_finish(self) -> None:
        super().on_finish()
        self.db_mgr.remove_session()

    def _attach_user_observability(self, raw_user: dict, user: User) -> None:
        setattr(user, "is_admin", raw_user.get("admin", False))
        try:
            from sentry_sdk import set_user

            set_user(
                {
                    "id": user.id,
                    "username": getattr(user, "hub_username", None)
                    or getattr(user, "lms_user_id", None),
                    "is_admin": getattr(user, "is_admin", False),
                }
            )
        except Exception:
            pass

        set_user_context(
            user_id=user.id,
            username=getattr(user, "hub_username", None)
            or getattr(user, "lms_user_id", None),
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

        user = await self.db_mgr.run_async(self.user_repo.get_by_hub_username, hub_username)

        if not user:
            auth_state: dict = {}
            try:
                hub_user = await self.hub_client.query_jupyterhub_api(
                    "GET",
                    url_path_join("users", hub_username),
                )
                raw_state = hub_user.get("auth_state") if isinstance(hub_user, dict) else {}
                if isinstance(raw_state, dict):
                    auth_state = raw_state
            except Exception as exc:
                # Fallback for when the service token lacks `read:users` / `admin:auth_state` or `enable_auth_state` is disabled (like with some Z2JH setups).
                self.log.warning(
                    "Could not fetch JupyterHub user metadata/auth_state for '%s' (%s); provisioning user directly from authenticated Hub token.",
                    hub_username,
                    exc,
                )

            lms_user_id = _extract_lms_user_id_from_auth_state(
                auth_state,
                hub_username,
                claim_path=self.config.lti.auth_state_lms_id_claim,
            )
            first_name, last_name, email = _extract_profile_from_auth_state(auth_state)

            try:
                user = await self.db_mgr.run_async(
                    self.user_repo.link_or_create,
                    hub_username,
                    lms_user_id,
                    first_name,
                    last_name,
                    email,
                )
            except Exception as exc:
                self.log.error("Failed to auto-provision user %s: %s", hub_username, exc)
                capture_exception(
                    exc,
                    tags={
                        "component": "handler_base",
                        "stage": "auto_provision_user",
                    },
                    extra={"hub_username": hub_username},
                )
                return None, None

            self.log.info(
                "Resolved/provisioned user record id='%s' (hub_username='%s', lms_user_id='%s')",
                user.id,
                user.hub_username,
                user.lms_user_id,
            )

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
