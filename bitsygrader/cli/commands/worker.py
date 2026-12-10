import asyncio

from bitsygrader.cli.commands.base import ServiceCommand
from bitsygrader.runtime import ServiceRuntime


class WorkerCommand(ServiceCommand):
    name = "bitsygrader worker"
    description = "Run grading workers and scheduled LTI tasks without serving HTTP."
    aliases = {"config": "WorkerCommand.config_file"}

    async def run(self, stop: asyncio.Event) -> None:
        runtime = ServiceRuntime(self.bgconfig, background=True)
        try:
            runtime.start_background()
            self.log.info("BitsyGrader worker started with %s grading workers", len(runtime.autograde_service.workers))
            await stop.wait()
        finally:
            await runtime.shutdown()
