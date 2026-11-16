from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import traceback
from collections.abc import Iterable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import nbformat
from traitlets.config import Configurable

from bitsygrader.autograde.executors.base import (
    BaseExecutor,
    ExecutionAsset,
    stage_assets_to_directory,
)
from bitsygrader.core.storage import StorageBackend

_CHDIR_LOCK = threading.Lock()


# ! Only for demonstration/development purposes; must not be used in production due to security risks!!!
class SimpleExecutor(BaseExecutor, Configurable):

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.log = logging.getLogger("SimpleExecutor")
        self.log.info("SimpleExecutor initialized")

    def _exec_cell_sync(self, cell_source: str, env: dict, workdir: Path | None = None) -> dict:
        buf = StringIO()
        try:
            self.log.info("Executing cell: %s...", cell_source[:30])
            if workdir is not None:
                with _CHDIR_LOCK:
                    prev_cwd = os.getcwd()
                    try:
                        os.chdir(workdir)
                        with redirect_stdout(buf), redirect_stderr(buf):
                            exec(cell_source, env)
                    finally:
                        os.chdir(prev_cwd)
            else:
                with redirect_stdout(buf), redirect_stderr(buf):
                    exec(cell_source, env)

            return {
                "success": True,
                "output": buf.getvalue(),
                "error": None,
            }
        except Exception:
            return {
                "success": False,
                "output": buf.getvalue(),
                "error": {"traceback": traceback.format_exc()},
            }

    async def execute_cell(self, cell_source, globals_dict=None):
        env = globals_dict if globals_dict is not None else {}
        return await asyncio.to_thread(self._exec_cell_sync, cell_source, env, None)

    async def execute_notebook(
        self,
        notebook: nbformat.NotebookNode,
        cell_ids: Iterable[str] | None = None,
        *,
        assets: Sequence[ExecutionAsset] | None = None,
        storage: StorageBackend | None = None,
    ):
        nb_id = getattr(notebook, "metadata", {}).get("name", None)
        total = len(notebook.cells)
        allowed = set(cell_ids) if cell_ids else None
        self.log.info("Executing NotebookNode name=%s with %s cells", nb_id, total)

        with tempfile.TemporaryDirectory(prefix="bitsygrader-simple-") as tmpdir:
            work_path = Path(tmpdir)
            await stage_assets_to_directory(assets, storage, work_path)

            results = {}
            env: dict = {}
            for cell in notebook.cells:
                cid = getattr(cell, "id", None)
                if cell.cell_type != "code":
                    continue
                if allowed is not None and cid not in allowed:
                    continue
                res = await asyncio.to_thread(self._exec_cell_sync, cell.source, env, work_path)
                results[cid] = res

            return results
