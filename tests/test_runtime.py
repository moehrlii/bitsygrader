import asyncio
from unittest.mock import AsyncMock

import pytest

from bitsygrader.config.config import BitsyGraderConfig
from bitsygrader.runtime import ServiceRuntime


@pytest.mark.asyncio
async def test_only_background_processes_schedule_lti_tasks(tmp_path, monkeypatch):
    cfg = BitsyGraderConfig()
    cfg.database.uri = "sqlite:///:memory:"
    cfg.storage.root_path = str(tmp_path)
    cfg.lti.enabled = True
    cfg.lti.sync_task.enabled = True
    client = AsyncMock()
    monkeypatch.setattr("bitsygrader.runtime._create_lti_client", lambda config: client)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def sync(task):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr("bitsygrader.runtime.LTISyncTask.sync", sync)
    api = ServiceRuntime(cfg, background=False)
    try:
        assert api.scheduler is None
        api.start_background()
        assert not started.is_set()
    finally:
        await api.shutdown()

    worker = ServiceRuntime(cfg, background=True)
    try:
        worker.start_background()
        await asyncio.wait_for(started.wait(), timeout=2)
        assert {job.id for job in worker.scheduler.scheduler.get_jobs()} == {"lti_sync", "lti_grade_outbox_retry"}
    finally:
        await worker.shutdown()
    assert cancelled.is_set()
