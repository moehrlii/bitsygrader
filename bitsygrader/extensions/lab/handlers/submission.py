import json

from tornado import web
from tornado.web import HTTPError

from bitsygrader.extensions.lab.handlers.base import LabBaseHandler


class LabAssignmentSubmitHandler(LabBaseHandler):

    @web.authenticated
    async def post(self, course_id: str, assignment_id: str):
        try:
            resp = await self.submission_service.submit_assignment(course_id, assignment_id)
            if not resp.success:
                error_msg = resp.error or "Assignment submission failed"
                if '"message":' in error_msg:
                    try:
                        nested_error = json.loads(error_msg.split(": ", 1)[1])
                        if "error" in nested_error and "message" in nested_error["error"]:
                            error_msg = nested_error["error"]["message"]
                    except Exception:
                        pass
                raise HTTPError(status_code=500, log_message=error_msg)

            self.set_status(200)
            self.set_header("Content-Type", "application/json")
            self.write(resp.model_dump_json(by_alias=True))
        except HTTPError:
            raise
        except Exception as e:
            raise HTTPError(status_code=500, log_message=f"Assignment submission failed: {e}")
