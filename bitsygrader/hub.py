from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from tornado.web import Application as WebApplication

from .autograde.service import AutogradingService
from .config.config import BitsyGraderConfig
from .core.database.connection import DatabaseManager
from .core.exceptions.config import ConfigurationError
from .core.storage import StorageBackend, create_storage_backend
from .core.utils.hub import HubApiClient
from .core.utils.lti import LTIClient, LTIConfig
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
from .tasks.lti_sync import LTISyncTask
from .tasks.scheduler import TaskScheduler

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
    def __init__(
        self,
        handlers,
        db_uri: str,
        config: BitsyGraderConfig,
        storage: Optional[StorageBackend] = None,
        scheduler: Optional[TaskScheduler] = None,
        **settings,
    ):
        self.log = logging.getLogger(__name__)
        self.config = config
        self.db_mgr = DatabaseManager(db_uri, config)
        if getattr(config.database, "auto_migrate", True):
            self.db_mgr.create_tables()

        self.storage = storage or create_storage_backend(config)
        self.hub_client = HubApiClient()
        self.scheduler = scheduler
        self._background_tasks: set[asyncio.Task] = set()

        settings.setdefault("config", config)
        settings.setdefault("db_mgr", self.db_mgr)
        super().__init__(handlers, **settings)

        if self.config.lti.enabled:
            try:
                priv_key = os.getenv("BITSYGRADER_LTI_PRIVATE_KEY")
                key_path = self.config.lti.key_path
                if not priv_key and key_path:
                    try:
                        with open(key_path, "r", encoding="utf-8") as f:
                            priv_key = f.read()
                    except Exception as e:
                        self.log.error("Failed to read LTI private key from %s: %s", key_path, e)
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
                self.lti_client: Optional[LTIClient] = LTIClient(lti_cfg)
            except Exception as e:
                logging.error("Failed to initialize LTI client: %s", e)
                self.lti_client = None
        else:
            self.lti_client = None

        self.autograde_service = AutogradingService(
            self.config,
            self.db_mgr,
            self.lti_client,
            storage=self.storage,
        )

    def _track_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def start_services(self, initial_lti_sync: Optional[LTISyncTask] = None) -> None:
        if self.autograde_service.enabled:
            self.autograde_service.log.info("Starting autograding service...")
            self._track_task(self.autograde_service.start())
        if initial_lti_sync is not None:
            self._track_task(initial_lti_sync.sync())

    async def shutdown(self) -> None:
        if self.scheduler is not None:
            self.scheduler.shutdown()

        await self.autograde_service.stop()

        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)

        if self.lti_client is not None:
            await self.lti_client.close()
        await self.hub_client.close()

        try:
            self.db_mgr.close()
        except Exception:
            pass


class BitsyGraderHubApp:
    def __init__(self, config: BitsyGraderConfig):
        self.config = config
        self.log = logging.getLogger(__name__)
        self.scheduler: Optional[TaskScheduler] = None

    def create_tornado_app(self, prefix: str = "") -> BitsyGraderApplication:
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

        self.scheduler = TaskScheduler(self.config)
        app = BitsyGraderApplication(
            routes,
            db_uri=self.config.database.uri,
            config=self.config,
            scheduler=self.scheduler,
            **settings,
        )

        lti_sync: Optional[LTISyncTask] = None
        if self.config.lti.enabled and self.config.lti.sync_task.enabled:
            lti_sync = LTISyncTask(self.config, app.db_mgr, client=app.lti_client)
            self.scheduler.add_job(
                func=lti_sync.sync,
                job_id="lti_sync",
                interval=self.config.lti.sync_task.interval,
            )
            self.log.info("LTI sync task scheduled")

        if self.config.lti.enabled and app.lti_client is not None:
            self.scheduler.add_job(
                func=app.autograde_service.retry_pending_lti_scores,
                job_id="lti_grade_outbox_retry",
                interval=self.config.autograde.lti_retry_interval,
            )

        try:
            loop = asyncio.get_running_loop()
            self.scheduler.start()
            loop.call_soon(app.start_services, lti_sync)
        except RuntimeError:
            # Event loop has not started yet (e.g., Tornado IOLoop.current().start() in CLI)
            from tornado.ioloop import IOLoop

            def _deferred_boot():
                self.scheduler.start()
                app.start_services(lti_sync)

            IOLoop.current().add_callback(_deferred_boot)

        return app
