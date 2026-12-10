from __future__ import annotations

import asyncio
import logging
import os

from .autograde.service import AutogradingService
from .config.config import BitsyGraderConfig
from .core.database.connection import DatabaseManager
from .core.storage import StorageBackend, create_storage_backend
from .core.utils.lti import LTIClient, LTIConfig
from .tasks.lti_sync import LTISyncTask
from .tasks.scheduler import TaskScheduler

logger = logging.getLogger(__name__)


def _create_lti_client(config: BitsyGraderConfig) -> LTIClient | None:
    if not config.lti.enabled:
        return None

    try:
        private_key = os.getenv("BITSYGRADER_LTI_PRIVATE_KEY")
        if not private_key and config.lti.key_path:
            with open(config.lti.key_path, encoding="utf-8") as key_file:
                private_key = key_file.read()
        lti_config = LTIConfig(
            client_id=config.lti.client_id,
            platform_url=config.lti.lms_url,
            token_url=config.lti.token_url,
            private_key=private_key,
            platform=config.lti.platform,
            lms_lti_url=config.lti.lti_url,
            nrps_url=config.lti.nrps_url,
            timeout=30,
        )
        return LTIClient(lti_config)
    except Exception as e:
        logger.error("Failed to initialize LTI client: %s", e)
        return None


class ServiceRuntime:
    """Shared resources for the HTTP service and the standalone worker."""

    def __init__(
        self,
        config: BitsyGraderConfig,
        *,
        background: bool,
        storage: StorageBackend | None = None,
    ):
        self.db_mgr = DatabaseManager(config.database.uri, config)
        if config.database.auto_migrate:
            self.db_mgr.create_tables()
        self.storage = storage or create_storage_backend(config)
        self.lti_client = _create_lti_client(config)
        self.autograde_service = AutogradingService(
            config, self.db_mgr, self.lti_client, storage=self.storage, load_workers=background,
        )
        self.scheduler = TaskScheduler(config) if background else None
        self.roster_sync: LTISyncTask | None = None
        self._startup_tasks: list[asyncio.Task] = []
        self._closing = False

        if self.scheduler is not None and config.lti.enabled:
            if config.lti.sync_task.enabled:
                self.roster_sync = LTISyncTask(config, self.db_mgr, client=self.lti_client)
                self.scheduler.add_job(
                    self.roster_sync.sync, "lti_sync", interval=config.lti.sync_task.interval,
                )
            if self.lti_client is not None:
                self.scheduler.add_job(
                    self.autograde_service.retry_pending_lti_scores,
                    "lti_grade_outbox_retry",
                    interval=config.autograde.lti_retry_interval,
                )

    def start_background(self) -> None:
        if self.scheduler is None or self._closing:
            return
        self.scheduler.start()
        if self.autograde_service.enabled:
            self._startup_tasks.append(asyncio.create_task(self.autograde_service.start()))
        if self.roster_sync is not None:
            self._startup_tasks.append(asyncio.create_task(self.roster_sync.sync()))

    async def shutdown(self) -> None:
        self._closing = True
        if self.scheduler is not None:
            await self.scheduler.shutdown()
        for task in self._startup_tasks:
            task.cancel()
        if self._startup_tasks:
            await asyncio.gather(*self._startup_tasks, return_exceptions=True)
        await self.autograde_service.stop()
        if self.lti_client is not None:
            await self.lti_client.close()
        self.db_mgr.close()
