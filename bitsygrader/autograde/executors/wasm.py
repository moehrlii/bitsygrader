from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Iterable, Sequence
from pathlib import Path

import nbformat
from traitlets import Integer, Unicode
from traitlets.config import Configurable

try:
    from wasmtime import Config, Engine, Linker, Module, Store, WasiConfig
except ImportError:  # Optional dependency (`wasm-executor` extra)
    Config = Engine = Linker = Module = Store = WasiConfig = None

from bitsygrader.autograde.executors.base import (
    BaseExecutor,
    ExecutionAsset,
    stage_assets_to_directory,
)
from bitsygrader.core.storage import StorageBackend


class WasmExecutor(BaseExecutor, Configurable):
    wasm_path = Unicode(
        "",
        help="Path to the Python WASM module.",
        allow_none=False,
    ).tag(config=True)

    stdlib_path = Unicode(
        "",
        help="Path to the Python stdlib WASM module.",
        allow_none=False,
    ).tag(config=True)

    memory_limit = Integer(
        1 << 28,  # 256MB
        help="Memory limit for the WASM execution in bytes.",
    ).tag(config=True)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.log = logging.getLogger("WasmExecutor")

        if Config is None:
            raise RuntimeError("wasmtime is not installed; install bitsygrader[wasm-executor].")
        if not os.path.exists(self.wasm_path):
            raise FileNotFoundError(f"WASM module not found at {self.wasm_path}")
        if not os.path.exists(self.stdlib_path):
            raise FileNotFoundError(f"Python standard library not found at {self.stdlib_path}")
        if self.memory_limit <= 0:
            raise ValueError("Memory limit must be positive")

    async def execute_cell(self, cell_source, globals_dict=None):
        pass

    async def execute_notebook(
        self,
        notebook: nbformat.NotebookNode,
        cell_ids: Iterable[str] | None = None,
        *,
        assets: Sequence[ExecutionAsset] | None = None,
        storage: StorageBackend | None = None,
    ):
        allowed = set(cell_ids) if cell_ids else None
        selected_cells = [
            c
            for c in notebook.cells
            if c.cell_type == "code" and (allowed is None or c.id in allowed)
        ]

        marker = uuid.uuid4().hex
        script = self._generate_script([c.source for c in selected_cells], marker)

        with tempfile.TemporaryDirectory(prefix="bitsygrader-wasm-") as chroot:
            chroot_path = Path(chroot)
            work_dir = chroot_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            await stage_assets_to_directory(assets, storage, work_dir)

            results = await asyncio.to_thread(self._run, script, marker, chroot_path, work_dir)
            if results is None:
                self.log.error("WASM execution failed")
                return {}

            cell_results = {}
            for cell, res in zip(selected_cells, results):
                cell_results[cell.id] = {
                    "success": res["success"],
                    "output": res["output"],
                    "error": res["error"],
                }
            return cell_results

    def _generate_script(self, cell_sources: list[str], marker: str) -> str:
        # Base64-encode JSON payload and use a per-run random marker to prevent injection & stdout spoofing
        encoded_cells = base64.b64encode(
            json.dumps(cell_sources).encode("utf-8")
        ).decode("ascii")

        return (
            "import base64, io, json, traceback\n"
            "from contextlib import redirect_stdout, redirect_stderr\n"
            f"_cells = json.loads(base64.b64decode({encoded_cells!r}).decode('utf-8'))\n"
            "_env = {}\n"
            "_results = []\n"
            "for _src in _cells:\n"
            "    _buf = io.StringIO()\n"
            "    try:\n"
            "        with redirect_stdout(_buf), redirect_stderr(_buf):\n"
            "            exec(_src, _env)\n"
            "        _ok, _err = True, None\n"
            "    except Exception:\n"
            "        _ok, _err = False, {'traceback': traceback.format_exc()}\n"
            "    _results.append({'success': _ok, 'output': _buf.getvalue(), 'error': _err})\n"
            f"print('---BEGIN_' + {marker!r} + '---')\n"
            "print(json.dumps(_results))\n"
            f"print('---END_' + {marker!r} + '---')\n"
        )

    def _run(self, script: str, marker: str, chroot_path: Path, work_dir: Path):
        engine_cfg = Config()
        engine_cfg.static_memory_maximum_size = self.memory_limit
        linker = Linker(Engine(engine_cfg))
        linker.define_wasi()

        python_module = Module.from_file(linker.engine, self.wasm_path)

        config = WasiConfig()
        config.argv = ("python", "-c", script)
        config.preopen_dir(self.stdlib_path, "/usr/local/lib/python3.11")

        out_log = str(chroot_path / "out.log")
        err_log = str(chroot_path / "err.log")
        config.stdout_file = out_log
        config.stderr_file = err_log
        config.preopen_dir(str(work_dir), ".")

        store = Store(linker.engine)
        store.set_wasi(config)

        begin_tag = f"---BEGIN_{marker}---"
        end_tag = f"---END_{marker}---"

        try:
            instance = linker.instantiate(store, python_module)
            start = instance.exports(store)["_start"]
            start(store)

            with open(out_log, encoding="utf-8", errors="replace") as f:
                output = f.read()

            in_results = False
            json_lines: list[str] = []
            for line in output.splitlines():
                if line == begin_tag:
                    in_results = True
                    continue
                if line == end_tag:
                    in_results = False
                    break
                if in_results:
                    json_lines.append(line)

            return json.loads("".join(json_lines))
        except Exception as e:
            err_text = ""
            if os.path.exists(err_log):
                with open(err_log, encoding="utf-8", errors="replace") as f:
                    err_text = f.read()
            self.log.error("WASM execution error: %s\nStderr: %s", e, err_text)
            return None
