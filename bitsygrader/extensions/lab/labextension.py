import logging
from pathlib import Path

from jupyterhub.utils import url_path_join
from traitlets import Integer, Unicode
from traitlets.config import Configurable

from bitsygrader.core.utils.hub import HubApiClient
from bitsygrader.extensions.lab.handlers.assignment import (
    LabAssignmentCreateHandler,
    LabAssignmentDeleteHandler,
    LabAssignmentFetchHandler,
    LabAssignmentGenerateHandler,
    LabAssignmentListHandler,
)
from bitsygrader.extensions.lab.handlers.auth import LabWhoAmIHandler
from bitsygrader.extensions.lab.handlers.course import (
    LabCourseCreateHandler,
    LabCourseDeleteHandler,
    LabCourseListHandler,
    LabCourseUpdateHandler,
)
from bitsygrader.extensions.lab.handlers.submission import LabAssignmentSubmitHandler

HANDLERS = [
    (r"/generate_assignment", LabAssignmentGenerateHandler),
    (r"/courses", LabCourseListHandler),
    (r"/courses/create", LabCourseCreateHandler),
    (r"/courses/(?P<course_id>[^/]+)/update", LabCourseUpdateHandler),
    (r"/courses/(?P<course_id>[^/]+)/delete", LabCourseDeleteHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments", LabAssignmentListHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments/create", LabAssignmentCreateHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/delete", LabAssignmentDeleteHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/fetch", LabAssignmentFetchHandler),
    (r"/courses/(?P<course_id>[^/]+)/assignments/(?P<assignment_id>[^/]+)/submit", LabAssignmentSubmitHandler),
    (r"/auth/whoami", LabWhoAmIHandler)
]

logger = logging.getLogger("bitsygrader.labextension")


class BitsyGraderLabConfig(Configurable):
    service_url = Unicode(
        "",
        help=(
            "Explicit URL to the central BitsyGrader Hub service "
            "Overrides BITSYGRADER_SERVICE_URL when set."
        ),
    ).tag(config=True)

    service_name = Unicode(
        "",
        help="JupyterHub service name for BitsyGrader.",
    ).tag(config=True)

    request_timeout = Integer(
        30,
        help="HTTP timeout to BitsyGrader service",
    ).tag(config=True)


def load_jupyter_server_extension(app):
    try:
        lab_cfg = BitsyGraderLabConfig(parent=app)
        webapp = app.web_app
        base_url = webapp.settings.get("base_url", "")
        hub_client = HubApiClient(
            timeout=lab_cfg.request_timeout,
            service_url=lab_cfg.service_url or None,
            service_name=lab_cfg.service_name or None,
        )
        webapp.settings["hub_client"] = hub_client
        webapp.settings["bitsygrader_lab_config"] = lab_cfg

        root_dir = getattr(getattr(app, "contents_manager", None), "root_dir", None) or getattr(
            app, "root_dir", None
        )
        if root_dir:
            webapp.settings["bitsygrader_workspace_root"] = Path(root_dir).expanduser().resolve()

        webapp.add_handlers(
            ".*$",
            [
                (url_path_join(base_url, "bitsygrader", path), handler)
                for path, handler in HANDLERS
            ],
        )
        logger.info(
            "BitsyGrader labextension loaded successfully (service_url=%s).",
            hub_client.service_url,
        )
    except Exception:
        logger.error("Failed to load BitsyGrader Lab extension", exc_info=True)
