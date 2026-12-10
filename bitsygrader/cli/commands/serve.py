import asyncio
import os
from urllib.parse import urlparse

from tornado.httpserver import HTTPServer
from traitlets import Bool, Int, Unicode

from bitsygrader.cli.commands.base import ServiceCommand
from bitsygrader.hub import BitsyGraderHubApp


class ServeCommand(ServiceCommand):
    name = "bitsygrader serve"
    description = "Start the BitsyGrader JupyterHub service."

    host = Unicode("localhost", help="Host to bind the server to.").tag(config=True)
    port = Int(12345, help="Port to bind the server to.").tag(config=True)
    api_only = Bool(False, help="Serve HTTP without grading workers or scheduled tasks.").tag(config=True)

    aliases = {
        "config": "ServeCommand.config_file",
        "host": "ServeCommand.host",
        "port": "ServeCommand.port",
    }
    flags = {
        **ServiceCommand.flags,
        "api-only": ({"ServeCommand": {"api_only": True}}, api_only.help),
    }

    async def run(self, stop: asyncio.Event) -> None:
        app = BitsyGraderHubApp(self.bgconfig).create_tornado_app(
            os.environ.get("JUPYTERHUB_SERVICE_PREFIX", ""), api_only=self.api_only,
        )
        server = HTTPServer(app)
        try:
            host, port = self.host, self.port
            service_url = os.environ.get("JUPYTERHUB_SERVICE_URL")
            if service_url:
                url = urlparse(service_url)
                host, port = url.hostname, url.port
            server.listen(port, address=host)
            self.log.info("BitsyGrader listening on %s:%s (api_only=%s)", host, port, self.api_only)
            await stop.wait()
        finally:
            server.stop()
            await server.close_all_connections()
            await app.shutdown()
