from tornado import web
from tornado.web import HTTPError

from bitsygrader.handlers.base import BaseHandler
from bitsygrader.schemas.base import APIResponse


class WhoAmIHandler(BaseHandler):

    @web.authenticated
    async def get(self):
        raw_user, user = await self.resolve_current_user()
        if not raw_user or not user:
            raise HTTPError(status_code=401, log_message="Unauthorized")

        user_info = {
            "first_name": user.first_name or "",
            "last_name": user.last_name or "",
            "username": user.hub_username or user.lms_user_id or user.id,
            "is_admin": getattr(user, "is_admin", False),
        }

        response = APIResponse.success_response(user_info)
        self.set_status(200)
        self.set_header("Content-Type", "application/json")
        self.write(response.model_dump_json(by_alias=True))
