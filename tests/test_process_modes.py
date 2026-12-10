import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager

import aiohttp
import nbformat
import pytest
import pytest_asyncio
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import Application, RequestHandler

from bitsygrader.core.models import Grade, GradingJob, Submission
from bitsygrader.core.models.enum import GradingJobStatus, SubmissionStatus

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.database]


class HubUserHandler(RequestHandler):
    def get(self):
        if self.request.headers.get("Authorization") != "token student-token":
            self.set_status(403)
            return
        self.write({"kind": "user", "name": "student", "admin": False,
                    "scopes": ["access:services!service=bitsygrader"]})


@pytest_asyncio.fixture
async def hub_url():
    sockets = bind_sockets(0, "127.0.0.1")
    server = HTTPServer(Application([(r"/hub/api/user", HubUserHandler)]))
    server.add_sockets(sockets)
    try:
        yield f"http://127.0.0.1:{sockets[0].getsockname()[1]}/hub/api"
    finally:
        server.stop()


@contextmanager
def run_command(tmp_path, config, env, *args):
    with (tmp_path / f"{args[0]}.log").open("w+") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "bitsygrader", *args, "--config", str(config)],
            stdout=log, stderr=subprocess.STDOUT, env=env,
        )
        try:
            yield proc
        except BaseException:
            log.seek(0)
            print(log.read())
            raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    assert proc.wait(timeout=10) == 0
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()


async def wait_for_status(postgres, proc, status):
    async def wait():
        while proc.poll() is None:
            with postgres.get_session() as session:
                if session.query(GradingJob).filter_by(status=status).count():
                    return
            await asyncio.sleep(0.05)
        pytest.fail(f"Process exited with code {proc.returncode} while waiting for {status.name}")

    await asyncio.wait_for(wait(), timeout=20)


@pytest.mark.parametrize("split", [False, True], ids=["combined", "api-and-worker"])
async def test_submit_and_grade_via_cli(postgres, assignment, tmp_path, unused_tcp_port, hub_url, split):
    config = tmp_path / "bitsygrader_config.py"
    config.write_text(
        "import os\n"
        "c.DatabaseConfig.uri = os.environ['TEST_DB_URI']\n"
        "c.StorageConfig.root_path = os.environ['TEST_STORAGE']\n"
        "c.AutogradeConfig.enabled = True\n"
        "c.AutogradeConfig.workers = 1\n"
        "c.AutogradeConfig.poll_interval = 0.05\n"
        "c.AutogradeConfig.lease_seconds = 5\n"
        "c.AutogradeConfig.executor_class = os.environ['TEST_EXECUTOR']\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("JUPYTERHUB_")}
    env.update(
        TEST_DB_URI=postgres.uri, TEST_STORAGE=str(tmp_path / "assets"),
        TEST_EXECUTOR="bitsygrader.autograde.executors.simple.SimpleExecutor",
        JUPYTERHUB_API_URL=hub_url, JUPYTERHUB_API_TOKEN="test-service-token",
        JUPYTERHUB_OAUTH_ACCESS_SCOPES=json.dumps(["access:services!service=bitsygrader"]),
        JUPYTERHUB_SERVICE_PREFIX="/services/bitsygrader/",
    )
    url = f"http://127.0.0.1:{unused_tcp_port}"
    args = ["serve", "--host=127.0.0.1", f"--port={unused_tcp_port}"]
    api_env = env.copy()
    if split:
        args.append("--api-only")
        # A separate API image does not need the worker's executor installed.
        api_env["TEST_EXECUTOR"] = "missing_executor_package.Executor"

    with run_command(tmp_path, config, api_env, *args) as api:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            async def ready():
                while api.poll() is None:
                    try:
                        async with client.get(f"{url}/health/ready") as response:
                            if response.status == 200:
                                return
                    except aiohttp.ClientConnectionError:
                        pass
                    await asyncio.sleep(0.05)
                pytest.fail(f"API exited with code {api.returncode}")

            await asyncio.wait_for(ready(), timeout=20)
            # Delay only the first worker so it can be killed while executing our fixture.
            cell = nbformat.v4.new_code_cell(
                "import os, time\ntime.sleep(int(os.getenv('TEST_GRADING_DELAY', '0')))\nanswer = 4"
            )
            cell.id = "answer"
            form = aiohttp.FormData()
            form.add_field("notebooks", nbformat.writes(nbformat.v4.new_notebook(cells=[cell])),
                           filename="exercise.ipynb", content_type="application/json")
            async with client.post(
                f"{url}/services/bitsygrader/courses/math/assignments/{assignment}/submit",
                data=form, headers={"Authorization": "token student-token"},
            ) as response:
                assert response.status == 201, await response.text()
                submission_id = (await response.json())["data"]["id"]

        if split:
            with postgres.get_session() as session:
                assert session.query(GradingJob).one().status == GradingJobStatus.QUEUED
            with run_command(tmp_path, config, dict(env, TEST_GRADING_DELAY="60"), "worker") as first:
                await wait_for_status(postgres, first, GradingJobStatus.RUNNING)
                first.kill()
                first.wait(timeout=5)
            with run_command(tmp_path, config, env, "worker") as replacement:
                await wait_for_status(postgres, replacement, GradingJobStatus.COMPLETED)
        else:
            await wait_for_status(postgres, api, GradingJobStatus.COMPLETED)

        with postgres.get_session() as session:
            assert session.query(GradingJob).one().attempts == (2 if split else 1)
            assert session.get(Submission, submission_id).status == SubmissionStatus.GRADED
            assert session.query(Grade).one().final_score == 5
