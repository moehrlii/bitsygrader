from __future__ import annotations

import logging
import os

from tornado.ioloop import IOLoop
from tornado.web import Application as WebApplication

from .config.config import BitsyGraderConfig
from .core.utils.hub import HubApiClient
from .handlers.assignment import (
    AssignmentCreateHandler,
    AssignmentDeleteHandler,
    AssignmentFetchHandler,
    AssignmentListHandler,
)
from .handlers.auth import WhoAmIHandler
from .handlers.course import (
    CourseCreateHandler,
    CourseDeleteHandler,
    CourseListHandler,
    CourseUpdateHandler,
)
from .handlers.health import LivenessHandler, ReadinessHandler
from .handlers.submission import AssignmentSubmitHandler
from .runtime import ServiceRuntime

HANDLERS = [
    (r"/health/live", LivenessHandler),
    (r"/health/ready", ReadinessHandler),
    (r"/courses", CourseListHandler),
    (r"/courses/create", CourseCreateHandler),
    (r"/courses/(?P<course_id>[^/]+)/update", CourseUpdateHandler),
    (r"/courses/(?P<course_id>[^/]+)/delete", CourseDeleteHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments", AssignmentListHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments/create", AssignmentCreateHandler),
    (
        r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/delete",
        AssignmentDeleteHandler,
    ),
    (
        r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/fetch",
        AssignmentFetchHandler,
    ),
    (
        r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/submit",
        AssignmentSubmitHandler,
    ),
    (r"/auth/whoami", WhoAmIHandler),
]


class BitsyGraderApplication(WebApplication):
    def __init__(self, handlers, config: BitsyGraderConfig, runtime: ServiceRuntime, **settings):
        self.config = config
        self.runtime = runtime
        self.db_mgr = runtime.db_mgr
        self.storage = runtime.storage
        self.lti_client = runtime.lti_client
        self.autograde_service = runtime.autograde_service
        self.hub_client = HubApiClient()

        settings.setdefault("config", config)
        settings.setdefault("db_mgr", self.db_mgr)
        super().__init__(handlers, **settings)

    async def shutdown(self) -> None:
        await self.hub_client.close()
        await self.runtime.shutdown()


class BitsyGraderHubApp:
    def __init__(self, config: BitsyGraderConfig):
        self.config = config
        self.log = logging.getLogger(__name__)

    def create_tornado_app(self, prefix: str = "", *, api_only: bool = False) -> BitsyGraderApplication:
        self.log.debug("Creating Tornado app with prefix %s", prefix)
        clean_prefix = prefix.rstrip("/")
        routes = [
            (f"{clean_prefix}{pattern}", handler) for pattern, handler in HANDLERS
        ]
        # Expose unprefixed /health/*
        if clean_prefix:
            routes.extend(
                [
                    (r"/health/live", LivenessHandler),
                    (r"/health/ready", ReadinessHandler),
                ]
            )

        if not self.config.database.uri:
            raise ValueError(
                "Database URI is not configured. Please set the database URI in the configuration."
            )

        settings = {
            "cookie_secret": os.urandom(32),
            "debug": False,
            "compress_response": True,
        }

        runtime = ServiceRuntime(self.config, background=not api_only)
        app = BitsyGraderApplication(routes, self.config, runtime, **settings)
        if not api_only:
            IOLoop.current().add_callback(runtime.start_background)
        return app
