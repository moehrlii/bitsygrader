from __future__ import annotations

import os
from abc import abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nbformat import NotebookNode
from traitlets.config import LoggingConfigurable

from bitsygrader.core.storage import (
    StorageBackend,
    StorageObjectNotFoundError,
    sanitize_relative_path,
)


@dataclass(frozen=True)
class ExecutionAsset:
    """Reference to an assignment asset required during notebook execution."""

    relative_path: str
    storage_key: str
    size: int | None = None


async def stage_assets_to_directory(
    assets: Sequence[ExecutionAsset] | None,
    storage: StorageBackend | None,
    target_dir: Path,
    *,
    file_mode: int = 0o644,
    dir_mode: int = 0o755,
) -> list[Path]:
    staged: list[Path] = []
    if not assets or storage is None:
        return staged

    resolved_root = target_dir.resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)

    for asset in assets:
        dest_path = sanitize_relative_path(resolved_root, asset.relative_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        parent = dest_path.parent
        while parent != resolved_root and resolved_root in parent.parents:
            try:
                os.chmod(parent, dir_mode)
            except OSError:
                pass
            parent = parent.parent

        try:
            await storage.stage_to_path(asset.storage_key, dest_path)
        except StorageObjectNotFoundError:
            continue

        try:
            os.chmod(dest_path, file_mode)
        except OSError:
            pass
        staged.append(dest_path)

    return staged


def extract_cell_results(
    executed_nb: NotebookNode,
    cell_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    allowed = set(cell_ids) if cell_ids is not None else None
    cell_results: dict[str, dict[str, Any]] = {}

    for cell in executed_nb.cells:
        cell_id = getattr(cell, "id", None)
        if cell_id is None or cell.cell_type != "code":
            continue
        if allowed is not None and cell_id not in allowed:
            continue

        if cell.get("execution_count") is None and not cell.get("outputs"):
            cell_results[cell_id] = {
                "success": False,
                "output": "",
                "error": {
                    "ename": "CellNotExecutedError",
                    "evalue": "Cell did not complete execution",
                    "traceback": "Cell did not complete execution (kernel terminated or timed out before cell finished).",
                },
            }
            continue

        flat_outputs: list[str] = []
        error_output: dict[str, Any] | None = None
        for output in cell.get("outputs", []):
            otype = output.get("output_type")
            if otype == "stream":
                text = output.get("text", "")
                if isinstance(text, list):
                    flat_outputs.append("".join(text))
                else:
                    flat_outputs.append(str(text))
            elif otype in {"execute_result", "display_data"}:
                data = output.get("data", {})
                if isinstance(data, dict):
                    text = data.get("text/plain")
                    if isinstance(text, list):
                        flat_outputs.append("".join(text))
                    elif isinstance(text, str):
                        flat_outputs.append(text)
            elif otype == "error":
                traceback_lines = output.get("traceback")
                if isinstance(traceback_lines, list):
                    trace_text = "\n".join(traceback_lines)
                else:
                    trace_text = str(traceback_lines or "")
                error_output = {
                    "ename": output.get("ename"),
                    "evalue": output.get("evalue"),
                    "traceback": trace_text,
                }

        cell_results[cell_id] = {
            "success": error_output is None,
            "output": "".join(flat_outputs),
            "error": error_output,
        }

    return cell_results


class BaseExecutor(LoggingConfigurable):

    @abstractmethod
    async def execute_cell(self, cell_source, globals_dict=None):
        pass

    @abstractmethod
    async def execute_notebook(
        self,
        notebook: NotebookNode,
        cell_ids: Iterable[str] | None = None,
        *,
        assets: Sequence[ExecutionAsset] | None = None,
        storage: StorageBackend | None = None,
    ):
        pass
