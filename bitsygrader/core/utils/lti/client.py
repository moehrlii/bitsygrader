from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp

try:
    import jwt

    HAS_DEPENDENCIES = True
except ImportError:
    HAS_DEPENDENCIES = False

from .config import LTIConfig
from .exceptions import (
    LTIAuthenticationError,
    LTIConfigurationError,
    LTIError,
    LTIRequestError,
)
from .models import Assignment, Member, Score

logger = logging.getLogger(__name__)


class LTIClient:

    def __init__(self, config: LTIConfig):
        if not HAS_DEPENDENCIES:
            raise LTIConfigurationError(
                "Required dependency (PyJWT) not installed"
            )

        config.validate()
        self.config = config
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0
        self._token_lock = asyncio.Lock()
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None

    async def _get_session(self) -> aiohttp.ClientSession:
        running_loop = asyncio.get_running_loop()
        if (
            self._session is None
            or self._session.closed
            or self._session_loop is not running_loop
        ):
            if self._session is not None and not self._session.closed:
                try:
                    await self._session.close()
                except Exception:
                    pass
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.config.timeout)
            )
            self._session_loop = running_loop
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._session_loop = None

    async def __aenter__(self) -> LTIClient:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        await self.close()
        return False

    def _generate_client_assertion(self) -> str:
        current_time = int(time.time())

        if self.config.platform == "canvas":
            issuer = self.config.client_id
        else:
            issuer = self.config.platform_url

        payload = {
            "iss": issuer,
            "sub": self.config.client_id,
            "aud": self.config.token_url,
            "iat": current_time,
            "exp": current_time + 3600,
            "jti": str(uuid.uuid4()),
        }

        try:
            return jwt.encode(payload, self.config.private_key, algorithm="RS256")
        except Exception as e:
            raise LTIAuthenticationError(f"Failed to generate client assertion: {e}")

    @staticmethod
    def _oauth_scopes() -> str:
        return " ".join(
            [
                "https://purl.imsglobal.org/spec/lti-ags/scope/lineitem",
                "https://purl.imsglobal.org/spec/lti-ags/scope/lineitem.readonly",
                "https://purl.imsglobal.org/spec/lti-ags/scope/result.readonly",
                "https://purl.imsglobal.org/spec/lti-ags/scope/score",
                "https://purl.imsglobal.org/spec/lti-nrps/scope/contextmembership.readonly",
            ]
        )

    async def _ensure_access_token(self) -> str:
        current_time = time.time()
        if self._access_token and current_time < self._token_expiry:
            return self._access_token

        async with self._token_lock:
            current_time = time.time()
            if self._access_token and current_time < self._token_expiry:
                return self._access_token

            client_assertion = self._generate_client_assertion()
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            data = {
                "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": client_assertion,
                "scope": self._oauth_scopes(),
            }

            session = await self._get_session()
            try:
                logger.debug("Requesting LTI access token from %s", self.config.token_url)
                async with session.post(
                    self.config.token_url,
                    headers=headers,
                    data=data,
                ) as response:
                    if not (200 <= response.status < 300):
                        body = await response.text()
                        raise LTIAuthenticationError(
                            f"Token endpoint returned {response.status}: {body}"
                        )
                    token_data = await response.json(content_type=None)
                    self._access_token = token_data["access_token"]
                    expires_in = int(token_data.get("expires_in", 3600))
                    self._token_expiry = current_time + max(60, expires_in - 300)
                    return self._access_token
            except LTIAuthenticationError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError) as e:
                raise LTIAuthenticationError(f"Failed to obtain access token: {e}") from e

    async def _make_authenticated_request(
        self,
        method: str,
        url: str,
        content_type: str,
        payload: Optional[Dict[str, Any]] = None,
        accept: Optional[str] = None,
    ) -> Any:
        access_token = await self._ensure_access_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": content_type,
        }
        if accept:
            headers["Accept"] = accept

        kwargs: Dict[str, Any] = {"headers": headers}
        if payload is not None:
            if method.lower() in {"post", "put"}:
                kwargs["json"] = payload
            else:
                kwargs["data"] = payload

        session = await self._get_session()
        try:
            logger.debug("Making %s request to %s", method.upper(), url)
            async with session.request(method, url, **kwargs) as response:
                raw = await response.read()
                if not (200 <= response.status < 300):
                    text = raw.decode("utf-8", errors="replace")
                    raise LTIRequestError(
                        f"LTI request {method.upper()} {url} failed with {response.status}: {text}"
                    )
                if not raw:
                    return {}
                return await response.json(content_type=None)
        except LTIRequestError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise LTIRequestError(f"Request failed: {e}") from e

    def _get_lineitem_path(self, course_id: str, assignment_id: str = None) -> str:
        if assignment_id and (
            assignment_id.startswith("http://") or assignment_id.startswith("https://")
        ):
            return assignment_id

        if self.config.platform == "canvas":
            base_path = f"{self.config.lms_lti_url}/{course_id}/line_items"
        else:
            base_path = f"{self.config.lms_lti_url}/{course_id}/lineitems"

        if assignment_id:
            return f"{base_path}/{assignment_id}"
        return base_path

    def _get_nrps_path(self, course_id: str) -> str:
        if self.config.nrps_url:
            if self.config.platform == "moodle":
                return f"{self.config.nrps_url}/CourseSection/{course_id}/bindings/1/memberships"
            else:
                return f"{self.config.nrps_url}/{course_id}/names_and_roles"

        if self.config.platform == "canvas":
            return f"{self.config.lms_lti_url}/{course_id}/names_and_roles"
        else:
            return f"{self.config.lms_lti_url}/CourseSection/{course_id}/bindings/1/memberships"

    def _extract_lineitem_id(self, full_id: str) -> str:
        patterns = [r"/line_items/(\d+)", r"/lineitems/(\d+)"]

        for pattern in patterns:
            match = re.search(pattern, full_id)
            if match:
                return match.group(1)

        try:
            parsed_url = urlparse(full_id)
            path_components = parsed_url.path.split("/")
            for component in path_components:
                if component.isdigit():
                    return component
        except Exception:
            pass

        raise ValueError(f"Could not extract lineitem ID from: {full_id}")

    def _build_assignment_model(self, item: Dict[str, Any]) -> Assignment:
        assignment = Assignment(
            id=item["id"],
            label=item["label"],
            score_maximum=item["scoreMaximum"],
            resource_id=item.get("resourceId"),
            tag=item.get("tag"),
            submission_start_date_time=item.get("submissionStartDateTime"),
            submission_end_date_time=item.get("submissionEndDateTime"),
        )
        try:
            assignment.numeric_id = self._extract_lineitem_id(assignment.id)
        except ValueError:
            assignment.numeric_id = None
        return assignment

    def _parse_member_data(self, member_data: Dict[str, Any]) -> Member:
        if self.config.platform == "canvas":
            return Member(
                user_id=member_data.get("user_id"),
                name=member_data.get("name"),
                given_name=member_data.get("given_name"),
                family_name=member_data.get("family_name"),
                email=member_data.get("email"),
                username=member_data.get("ext_user_username"),
                roles=member_data.get("roles", []),
                status=member_data.get("status"),
            )
        else:
            member = member_data.get("member", member_data)
            return Member(
                user_id=member.get("userId"),
                name=member.get("name"),
                given_name=member.get("givenName"),
                family_name=member.get("familyName"),
                email=member.get("email"),
                username=member.get("ext_user_username"),
                roles=member_data.get("role", member_data.get("roles", [])),
                status=member_data.get("status"),
            )

    def _parse_memberships_payload(
        self,
        data: Dict[str, Any],
        role_filter: Optional[str] = None,
    ) -> List[Member]:
        memberships_data = []
        if "pageOf" in data and "membershipSubject" in data["pageOf"]:
            memberships_data = data["pageOf"]["membershipSubject"].get(
                "membership", []
            )
        elif "members" in data:
            memberships_data = data["members"]

        members = []
        for member_data in memberships_data:
            member = self._parse_member_data(member_data)
            if role_filter:
                if any(role_filter.lower() in role.lower() for role in member.roles):
                    members.append(member)
            else:
                members.append(member)
        return members

    # --- LTI Operations ---

    async def get_assignments(self, course_id: str) -> List[Assignment]:
        url = self._get_lineitem_path(course_id)
        data = await self._make_authenticated_request(
            "get",
            url,
            content_type="application/json",
            accept="application/vnd.ims.lis.v2.lineitemcontainer+json",
        )
        return [self._build_assignment_model(item) for item in (data or [])]

    async def create_assignment(
        self,
        course_id: str,
        label: str,
        score_maximum: float,
        tag: str = None,
        resource_id: str = None,
        submission_start_date_time: str = None,
        submission_end_date_time: str = None,
    ) -> Assignment:
        url = self._get_lineitem_path(course_id)
        content_type = "application/vnd.ims.lis.v2.lineitem+json"
        payload: Dict[str, Any] = {
            "label": label,
            "scoreMaximum": score_maximum,
            "resourceId": resource_id or str(uuid.uuid4()),
        }
        if tag:
            payload["tag"] = tag
        if submission_start_date_time:
            payload["submissionStartDateTime"] = submission_start_date_time
        if submission_end_date_time:
            payload["submissionEndDateTime"] = submission_end_date_time

        assignment_data = await self._make_authenticated_request(
            "post", url, content_type, payload
        )
        return self._build_assignment_model(assignment_data)

    async def update_assignment(
        self,
        course_id: str,
        assignment_id: str,
        label: str = None,
        score_maximum: float = None,
        tag: str = None,
    ) -> Assignment:
        url = self._get_lineitem_path(course_id, assignment_id)
        content_type = "application/vnd.ims.lis.v2.lineitem+json"
        payload: Dict[str, Any] = {}
        if label is not None:
            payload["label"] = label
        if score_maximum is not None:
            payload["scoreMaximum"] = score_maximum
        if tag is not None:
            payload["tag"] = tag
        if not payload:
            raise ValueError("At least one update field must be provided")

        assignment_data = await self._make_authenticated_request(
            "put", url, content_type, payload
        )
        return self._build_assignment_model(assignment_data)

    async def submit_score(
        self,
        course_id: str,
        assignment_id: str,
        user_id: str,
        score: float,
        score_max: float = None,
        comment: str = "",
        activity_progress: str = "Completed",
        grading_progress: str = "FullyGraded",
    ) -> Dict[str, Any]:
        lineitem_url = self._get_lineitem_path(course_id, assignment_id)
        url_parts = lineitem_url.split("?", 1)
        base_url = url_parts[0]
        query_params = url_parts[1] if len(url_parts) > 1 else ""

        url = f"{base_url}/scores"
        if query_params:
            url += f"?{query_params}"
        content_type = "application/vnd.ims.lis.v1.score+json"

        payload: Dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "userId": user_id,
            "scoreGiven": score,
            "comment": comment or "",
            "activityProgress": activity_progress,
            "gradingProgress": grading_progress,
        }
        if score_max is not None:
            payload["scoreMaximum"] = score_max

        return await self._make_authenticated_request("post", url, content_type, payload)

    async def get_scores(
        self, course_id: str, assignment_id: str, user_id: str = None
    ) -> List[Dict[str, Any]]:
        url = f"{self._get_lineitem_path(course_id, assignment_id)}/results"
        if user_id:
            url += f"?user_id={user_id}"
        return await self._make_authenticated_request(
            "get",
            url,
            content_type="application/json",
            accept="application/vnd.ims.lis.v2.resultcontainer+json",
        )

    async def get_assignment(self, course_id: str, assignment_id: str) -> Assignment:
        url = self._get_lineitem_path(course_id, assignment_id)
        data = await self._make_authenticated_request(
            "get",
            url,
            content_type="application/json",
            accept="application/vnd.ims.lis.v2.lineitem+json",
        )
        return self._build_assignment_model(data)

    async def delete_assignment(self, course_id: str, assignment_id: str) -> Dict[str, Any]:
        url = self._get_lineitem_path(course_id, assignment_id)
        return await self._make_authenticated_request(
            "delete",
            url,
            content_type="application/vnd.ims.lis.v2.lineitem+json",
        )

    async def get_memberships(
        self, course_id: str, role_filter: Optional[str] = None
    ) -> List[Member]:
        url = self._get_nrps_path(course_id)
        data = await self._make_authenticated_request(
            "get",
            url,
            content_type="application/json",
            accept="application/vnd.ims.lis.v2.membershipcontainer+json",
        )
        return self._parse_memberships_payload(data or {}, role_filter=role_filter)

    async def get_instructors(self, course_id: str) -> List[Member]:
        members = await self.get_memberships(course_id)
        return [m for m in members if m.is_instructor]

    async def get_students(self, course_id: str) -> List[Member]:
        members = await self.get_memberships(course_id)
        return [m for m in members if m.is_student]
