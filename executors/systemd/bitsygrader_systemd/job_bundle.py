from __future__ import annotations

import copy
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import nbformat

_BOOTSTRAP_SOURCE_PATH = Path(__file__).with_name("kernel_bootstrap.py")


@dataclass
class JobBundle:

    job_id: str
    root: Path
    result_filename: str = "results.json"

    bundle_dir: Path = field(init=False)
    control_dir: Path = field(init=False)
    work_dir: Path = field(init=False)
    ipc_dir: Path = field(init=False)
    notebook_path: Path = field(init=False)
    manifest_path: Path = field(init=False)
    result_path: Path = field(init=False)
    bootstrap_path: Path = field(init=False)
    unit_connection_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.bundle_dir = self.root / self.job_id
        self.control_dir = self.bundle_dir / "control"
        self.work_dir = self.bundle_dir / "work"
        self.ipc_dir = self.bundle_dir / "ipc"

        self.notebook_path = self.control_dir / "submission.ipynb"
        self.manifest_path = self.control_dir / "manifest.json"
        self.result_path = self.control_dir / self.result_filename
        self.bootstrap_path = self.control_dir / "kernel_bootstrap.py"
        self.unit_connection_path = self.ipc_dir / "kernel.json"

    @staticmethod
    def new(job_root: Path, result_filename: str = "results.json") -> "JobBundle":
        job_id = uuid.uuid4().hex
        return JobBundle(job_id=job_id, root=job_root, result_filename=result_filename)

    def initialise(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

        self.bundle_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.bundle_dir, 0o700)

        self.control_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.control_dir, 0o700)

        # Accessible to DynamicUser when bind-mounted directly at /work and /ipc by PID 1,
        # while unreachable from other host users because bundle_dir & root are 0700 :-P
        self.work_dir.mkdir(mode=0o777, parents=True, exist_ok=True)
        os.chmod(self.work_dir, 0o777)

        self.ipc_dir.mkdir(mode=0o777, parents=True, exist_ok=True)
        os.chmod(self.ipc_dir, 0o777)

        shutil.copyfile(_BOOTSTRAP_SOURCE_PATH, self.bootstrap_path)
        os.chmod(self.bootstrap_path, 0o444)

    def write_notebook(
        self,
        notebook: nbformat.NotebookNode,
        cell_ids: Iterable[str] | None = None,
    ) -> nbformat.NotebookNode:
        filtered = copy.deepcopy(notebook)
        if cell_ids is not None:
            allowed = set(cell_ids)
            filtered.cells = [
                cell for cell in filtered.cells if getattr(cell, "id", None) in allowed
            ]
        nbformat.write(filtered, self.notebook_path)
        os.chmod(self.notebook_path, 0o600)
        return filtered

    def write_manifest(self, metadata: Mapping[str, object]) -> None:
        self.manifest_path.write_text(json.dumps(metadata), encoding="utf-8")
        os.chmod(self.manifest_path, 0o600)

    def prepare_result_file(self) -> None:
        self.write_results({})

    def write_results(self, payload: Mapping[str, Any]) -> None:
        self.result_path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(self.result_path, 0o600)

    def prepare_ipc_connection(self, kernel_name: str = "python3") -> tuple[dict[str, Any], dict[str, Any]]:
        """Create matching ZMQ IPC connection dicts for the host supervisor and inside-unit kernel."""
        key = uuid.uuid4().hex
        base_ports = {
            "transport": "ipc",
            "shell_port": 1,
            "iopub_port": 2,
            "stdin_port": 3,
            "hb_port": 4,
            "control_port": 5,
            "signature_scheme": "hmac-sha256",
            "key": key,
            "kernel_name": kernel_name or "python3",
        }
        host_conn = {
            **base_ports,
            "ip": str(self.ipc_dir / "kernel"),
        }
        unit_conn = {
            **base_ports,
            "ip": "/ipc/kernel",
        }
        self.unit_connection_path.write_text(json.dumps(unit_conn), encoding="utf-8")
        os.chmod(self.unit_connection_path, 0o644)
        return host_conn, unit_conn

    def ipc_sockets_ready(self) -> bool:
        return all((self.ipc_dir / f"kernel-{port}").exists() for port in range(1, 6))

    def read_manifest(self) -> Mapping[str, object] | None:
        if not self.manifest_path.exists():
            return None
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def read_results(self) -> dict[str, Any] | None:
        if not self.result_path.exists():
            return None
        return json.loads(self.result_path.read_text(encoding="utf-8"))

    def cleanup(self) -> None:
        if self.bundle_dir.exists():
            shutil.rmtree(self.bundle_dir, ignore_errors=True)
