from tornado import web
from tornado.web import HTTPError

from bitsygrader.extensions.lab.handlers.base import LabBaseHandler
from bitsygrader.extensions.lab.schemas.base import LabAPIResponse, extract_upstream_error


class LabWhoAmIHandler(LabBaseHandler):

    @web.authenticated
    async def get(self):
        try:
            response = await self.hub_client.query_hub_service(
                method="GET",
                api_path="/auth/whoami",
                params={},
            )
            resp = LabAPIResponse.model_validate(response)
            self.set_status(200)
            self.set_header("Content-Type", "application/json")
            self.write(resp.model_dump_json(by_alias=True))
        except HTTPError:
            raise
        except Exception as e:
            msg, code = extract_upstream_error(e, "Failed to request user info")
            raise HTTPError(status_code=code, log_message=msg)
