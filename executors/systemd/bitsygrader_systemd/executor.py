from __future__ import annotations

import asyncio
import logging
import os
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import nbformat
from jupyter_client.manager import AsyncKernelManager
from nbclient import NotebookClient
from nbclient.exceptions import CellControlSignal, CellTimeoutError, DeadKernelError
from traitlets import Instance
from traitlets.config import Configurable

from bitsygrader.autograde.executors.base import (
    BaseExecutor,
    ExecutionAsset,
    extract_cell_results,
    stage_assets_to_directory,
)
from bitsygrader.core.storage import StorageBackend

from .config import SystemdExecutorConfig
from .job_bundle import JobBundle
from .systemd_runner import (
    build_systemd_run_command,
    ensure_private_directory,
    fetch_unit_logs,
    launch_transient_unit,
    query_unit_state,
    render_environment_file,
    stop_unit,
)

_UNIT_BOOTSTRAP_MOUNT = "/run/bitsygrader-kernel-bootstrap.py"
_UNIT_CONNECTION_MOUNT = "/ipc/kernel.json"
_UNIT_WORKDIR_MOUNT = "/work"
_UNIT_IPC_MOUNT = "/ipc"


class _ExternalUnitKernelManager(AsyncKernelManager):
    """AsyncKernelManager attached to an already-launched systemd-sandboxed kernel."""

    def __init__(
        self,
        *,
        unit_name: str,
        user_mode: bool,
        state_querier=query_unit_state,
        unit_stopper=stop_unit,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._unit_name = unit_name
        self._user_mode = user_mode
        self._state_querier = state_querier
        self._unit_stopper = unit_stopper
        self._active = True

    @property
    def has_kernel(self) -> bool:
        return self._active

    async def _async_is_alive(self) -> bool:
        if not self._active:
            return False
        state = await self._state_querier(self._unit_name, user_mode=self._user_mode)
        if state in {"dead", "inactive", "failed"}:
            self._active = False
            return False
        return True

    async def _async_shutdown_kernel(self, now: bool = False, restart: bool = False) -> None:
        self._active = False
        await self._unit_stopper(self._unit_name, user_mode=self._user_mode)

    async def _async_interrupt_kernel(self) -> None:
        await self._unit_stopper(self._unit_name, user_mode=self._user_mode)
        self._active = False


class SystemdExecutor(BaseExecutor, Configurable):
    """Privilege-separated systemd autograding executor.

    Security architecture: # TODO: Add link to documentation/document the sec concept
    """

    executor_config = Instance(SystemdExecutorConfig, allow_none=True)

    def __init__(self, **kwargs):
        config = kwargs.pop("systemd_executor_config", None)
        super().__init__(**kwargs)
        self.log = logging.getLogger("SystemdExecutor")
        self.executor_config = config or SystemdExecutorConfig(parent=self)

    async def execute_cell(self, cell_source, globals_dict=None):
        raise NotImplementedError("SystemdExecutor only supports notebook-level execution")

    def _resolve_python_executable(self) -> str:
        cfg = self.executor_config
        if cfg.python_executable and cfg.python_executable.strip():
            return cfg.python_executable.strip()
        if cfg.runner_entrypoint and cfg.runner_entrypoint.strip():
            parts = shlex.split(cfg.runner_entrypoint)
            if parts:
                return parts[0]
        return "python3"

    def _build_unit_properties(self, bundle: JobBundle) -> dict[str, Any]:
        cfg = self.executor_config
        workdir_mount = cfg.working_directory or _UNIT_WORKDIR_MOUNT
        properties: dict[str, Any] = {
            "KillMode": "control-group",
            "PrivateTmp": "true",
            "ProtectHome": "true",
            "ProtectSystem": "strict",
            "PrivateDevices": "true",
            "ProtectKernelTunables": "true",
            "ProtectKernelModules": "true",
            "ProtectControlGroups": "true",
            "NoNewPrivileges": "true",
            "RestrictSUIDSGID": "true",
            "LockPersonality": "true",
            "BindPaths": [
                f"{bundle.work_dir}:{workdir_mount}",
                f"{bundle.ipc_dir}:{_UNIT_IPC_MOUNT}",
            ],
            "BindReadOnlyPaths": [
                f"{bundle.bootstrap_path}:{_UNIT_BOOTSTRAP_MOUNT}",
            ],
        }

        if not cfg.user_mode:
            properties["DynamicUser"] = "yes"

        if cfg.private_network:
            properties["PrivateNetwork"] = "true"
            properties["RestrictAddressFamilies"] = "AF_UNIX"
        else:
            properties["RestrictAddressFamilies"] = "AF_UNIX AF_INET AF_INET6"

        if cfg.memory_max:
            properties["MemoryMax"] = cfg.memory_max
        if cfg.cpu_quota:
            properties["CPUQuota"] = cfg.cpu_quota

        return properties

    async def _launch_unit(self, command: Sequence[str]) -> int:
        return await launch_transient_unit(command)

    async def _query_state(self, unit_name: str) -> str:
        return await query_unit_state(unit_name, user_mode=self.executor_config.user_mode)

    async def _stop_unit(self, unit_name: str) -> int:
        return await stop_unit(unit_name, user_mode=self.executor_config.user_mode)

    async def _collect_journal(self, unit_name: str, max_lines: int) -> str:
        try:
            return await fetch_unit_logs(
                unit_name,
                max_lines,
                user_mode=self.executor_config.user_mode,
            )
        except Exception as exc:
            self.log.error("Failed to collect journal for %s: %s", unit_name, exc)
            return ""

    async def _wait_for_ipc_sockets(self, bundle: JobBundle, unit_name: str, timeout: int) -> str:
        attempts = max(1, int(timeout * 20))
        for step in range(attempts):
            if bundle.ipc_sockets_ready():
                return "ready"
            if step % 10 == 9:
                state = await self._query_state(unit_name)
                if state in {"dead", "inactive", "failed"}:
                    return state
            await asyncio.sleep(0.05)
        return "timeout"

    async def _execute_over_ipc(
        self,
        working_nb: nbformat.NotebookNode,
        host_conn: dict[str, Any],
        ipc_dir: Path,
        unit_name: str,
        timeout: int,
    ) -> tuple[str, dict[str, Any] | None]:
        cfg = self.executor_config
        ipc_dir_fd: int | None = None
        effective_conn = dict(host_conn)

        # Bypass Linux's 108-byte AF_UNIX `sockaddr_un.sun_path` limit (107 chars + NUL) when
        # `job_root` is deeply nested (ZMQ appends `-1`..`-5` to `ip`). Opening `ipc_dir` as a
        # directory FD lets the kernel resolve a short `/proc/self/fd/<fd>/kernel-<port>` path
        # directly to the same socket inode without changing cwd or creating symlinks:
        #
        #   <deep job_root>/<32-char job_id>/ipc/kernel-5  (> 107 bytes -> FAILS)
        #   |______________________________/
        #                  |  os.open(O_DIRECTORY) -> ipc_dir_fd
        #                  v
        #   /proc/self/fd/<fd>/kernel-5                    (~26 bytes   -> OK, same inode)
        #
        # ref: ChatGPT :-P, https://github.com/curl/curl/blob/master/docs/libcurl/opts/CURLOPT_UNIX_SOCKET_PATH.md
        if len(effective_conn.get("ip", "")) > 85 and Path("/proc/self/fd").is_dir():
            ipc_dir_fd = os.open(ipc_dir, os.O_RDONLY | os.O_DIRECTORY)
            effective_conn["ip"] = f"/proc/self/fd/{ipc_dir_fd}/kernel"

        km = _ExternalUnitKernelManager(
            unit_name=unit_name,
            user_mode=cfg.user_mode,
            state_querier=lambda name, user_mode: self._query_state(name),
            unit_stopper=lambda name, user_mode: self._stop_unit(name),
        )
        km.load_connection_info(effective_conn)
        kc = km.client()
        kc.start_channels()

        nb_client = NotebookClient(
            working_nb,
            km=km,
            timeout=timeout,
            allow_errors=True,
        )
        nb_client.kc = kc
        nb_client.reset_execution_trackers()

        async def _run_all_cells() -> None:
            await kc.wait_for_ready(timeout=max(5, cfg.kernel_startup_timeout))
            for idx, cell in enumerate(working_nb.cells):
                await nb_client.async_execute_cell(cell, idx)

        try:
            await asyncio.wait_for(_run_all_cells(), timeout=timeout)
            return "ok", None
        except asyncio.TimeoutError:
            return "timeout", {"message": f"Notebook execution timed out after {timeout}s"}
        except (CellTimeoutError, DeadKernelError, CellControlSignal) as exc:
            return "error", {"message": str(exc)}
        except Exception as exc:
            return "error", {"message": str(exc)}
        finally:
            try:
                kc.stop_channels()
            except Exception:
                pass
            nb_client.kc = None
            if ipc_dir_fd is not None:
                try:
                    os.close(ipc_dir_fd)
                except OSError:
                    pass

    async def execute_notebook(
        self,
        notebook: nbformat.NotebookNode,
        cell_ids: Iterable[str] | None = None,
        *,
        assets: Sequence[ExecutionAsset] | None = None,
        storage: StorageBackend | None = None,
    ):
        cfg = self.executor_config
        job_root = ensure_private_directory(Path(cfg.job_root))
        bundle = JobBundle.new(job_root, cfg.result_filename)
        bundle.initialise()

        requested_cells = list(cell_ids) if cell_ids is not None else [
            getattr(c, "id", None)
            for c in notebook.cells
            if c.cell_type == "code" and getattr(c, "id", None) is not None
        ]

        unit_name = cfg.unit_name_template.format(job_id=bundle.job_id)
        env_file: Path | None = None

        try:
            # Stage ONLY assignment assets into /work; notebook & results remain in 0700 control_dir
            await stage_assets_to_directory(
                assets,
                storage,
                bundle.work_dir,
                file_mode=0o644,
                dir_mode=0o755,
            )
            working_nb = bundle.write_notebook(notebook, cell_ids)
            bundle.write_manifest({"cells": requested_cells})
            bundle.prepare_result_file()

            kernel_name = (
                working_nb.metadata.get("kernelspec", {}).get("name")
                if isinstance(working_nb.metadata, dict)
                else None
            ) or "python3"

            host_conn, _ = bundle.prepare_ipc_connection(kernel_name=kernel_name)

            env_dir = ensure_private_directory(Path(cfg.runtime_directory_root))
            env_file = render_environment_file(
                env_dir,
                unit_name,
                {
                    "HOME": "/tmp",
                    "IPYTHONDIR": "/tmp/.ipython",
                },
            )

            workdir_mount = Path(cfg.working_directory or _UNIT_WORKDIR_MOUNT)
            python_exe = self._resolve_python_executable()
            exec_cmd = [
                python_exe,
                _UNIT_BOOTSTRAP_MOUNT,
                _UNIT_CONNECTION_MOUNT,
                str(workdir_mount),
                kernel_name,
            ]
            properties = self._build_unit_properties(bundle)

            command = build_systemd_run_command(
                unit_name=unit_name,
                exec_cmd=exec_cmd,
                workdir=workdir_mount,
                properties=properties,
                env_file=env_file,
                slice_name=cfg.unit_slice or None,
                user_mode=cfg.user_mode,
            )

            self.log.debug("Launching sandboxed kernel unit %s", unit_name)
            return_code = await self._launch_unit(command)

            exec_status = "error"
            exec_error: dict[str, Any] | None = None
            unit_state = "unknown"

            if return_code != 0:
                self.log.error("systemd-run exited with code %s for %s", return_code, unit_name)
                exec_error = {"message": f"systemd-run failed with exit code {return_code}"}
            else:
                socket_state = await self._wait_for_ipc_sockets(
                    bundle,
                    unit_name,
                    timeout=cfg.kernel_startup_timeout,
                )
                if socket_state != "ready":
                    unit_state = socket_state
                    exec_error = {
                        "message": f"Sandboxed kernel failed to bind IPC sockets (state={socket_state})"
                    }
                else:
                    exec_status, exec_error = await self._execute_over_ipc(
                        working_nb,
                        host_conn,
                        bundle.ipc_dir,
                        unit_name=unit_name,
                        timeout=cfg.start_timeout,
                    )
                    unit_state = await self._query_state(unit_name)

            cells = extract_cell_results(working_nb, requested_cells)
            for cid in requested_cells:
                if cid is None:
                    continue
                cells.setdefault(
                    cid,
                    {
                        "success": False,
                        "output": "",
                        "error": exec_error
                        or {
                            "message": "No output produced",
                            "traceback": f"Cell {cid} did not complete execution",
                        },
                    },
                )

            failure_detected = (
                return_code != 0
                or exec_status in {"error", "timeout"}
                or unit_state in {"failed", "timeout"}
            )

            results_payload: dict[str, Any] = {
                "cells": cells,
                "status": "error" if failure_detected else "ok",
                "error": exec_error,
                "metadata": {
                    "unit_state": "timeout" if exec_status == "timeout" else unit_state,
                    "systemd_return_code": return_code,
                },
            }

            if failure_detected:
                journal = await self._collect_journal(unit_name, cfg.journal_max_lines)
                results_payload["metadata"]["journal"] = journal
                if return_code != 0 or exec_status == "timeout":
                    err_msg = (exec_error or {}).get("message", "Execution failed")
                    for record in cells.values():
                        if not record.get("success") and record.get("error") is None:
                            record["error"] = {"message": err_msg, "traceback": err_msg}

            bundle.write_results(results_payload)
            return cells

        finally:
            try:
                await self._stop_unit(unit_name)
            except Exception:
                pass
            if env_file is not None:
                try:
                    env_file.unlink(missing_ok=True)
                except OSError:
                    pass
            if not cfg.preserve_job_artifacts:
                bundle.cleanup()
