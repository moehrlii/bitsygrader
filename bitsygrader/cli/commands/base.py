from __future__ import annotations

import asyncio
import signal

from traitlets import Unicode
from traitlets.config import Application, PyFileConfigLoader

from bitsygrader.config.config import BitsyGraderConfig
from bitsygrader.core.observability import capture_exception, init_observability, set_span_attributes


class ServiceCommand(Application):
    config_file = Unicode(
        "bitsygrader_config.py", help="Path to the BitsyGrader service configuration file."
    ).tag(config=True)

    def initialize(self, argv=None):
        super().initialize(argv)
        try:
            config = PyFileConfigLoader(self.config_file).load_config()
            config.merge(self.cli_config)
            self.update_config(config)
        except Exception as e:
            self.log.error("Failed to load configuration file '%s': %s", self.config_file, e)
            capture_exception(e, tags={"component": self.name, "stage": "load_config"})
            raise
        self.bgconfig = BitsyGraderConfig(parent=self)

    def start(self) -> None:
        try:
            state = init_observability(self.log)
            set_span_attributes({
                "service.component": self.name,
                "service.config_file": self.config_file,
                "service.observability.enabled_backends": ",".join(k for k, v in state.items() if v),
            })
        except Exception as e:
            self.log.warning("Observability initialisation failed: %s", e)

        try:
            asyncio.run(self._run_until_stopped())
        except KeyboardInterrupt:
            pass
        except Exception as e:
            capture_exception(e, tags={"component": self.name, "stage": "run"})
            raise

    async def _run_until_stopped(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        signals = []
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except NotImplementedError:
                    break
                signals.append(sig)
            await self.run(stop)
        finally:
            for sig in signals:
                loop.remove_signal_handler(sig)

    async def run(self, stop: asyncio.Event) -> None:
        raise NotImplementedError
